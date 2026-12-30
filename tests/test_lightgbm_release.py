"""Regression tests for the public LightGBM-only release."""
from types import SimpleNamespace
import numpy as np
import pytest


def signals(fs=128, seconds=130):
    return np.random.default_rng(8).normal(size=(2, int(fs*seconds)))


@pytest.mark.parametrize("fs", [100, 128, 256.25])
def test_stream_fragmentation_and_future(fs):
    pytest.importorskip("lightgbm")
    from misleep.staging import ClosedLoopScorer, StreamOptions, extract_features, replay_features
    eeg, emg = signals(fs)
    opts = StreamOptions(warmup=12, refresh=6, stable=1, threshold=.5)
    ref = replay_features(extract_features(eeg, emg, fs), options=opts)
    live = ClosedLoopScorer(fs, options=opts)
    got = []
    for i in range(0, len(eeg), 77):
        got.extend(live.push(eeg[i:i+77], emg[i:i+77], start_sample=i))
    # A fractional final sample can only complete after it arrives.
    assert 25 <= len(got) <= 26
    assert all(d.label == 4 and not d.proposal for d in got[:12])
    assert any(d.label in (1, 2, 3) for d in got[12:])
    np.testing.assert_allclose([d.support for d in got], [d.support for d in ref[:len(got)]], atol=1e-7)
    altered = eeg.copy()
    altered[round(100*fs):] = 0
    other = replay_features(extract_features(altered, emg, fs), options=opts)
    assert ref[:20] == other[:20]
    assert other[-1].label == 4 and not other[-1].proposal


def test_live_clock_gap_and_preroll():
    pytest.importorskip("lightgbm")
    from misleep.staging import ClosedLoopScorer, StreamOptions
    opts = StreamOptions(warmup=12, target=3, threshold=0.01, stable=1)
    a, b = signals()
    scorer = ClosedLoopScorer(128, options=opts)
    with pytest.raises(ValueError):
        scorer.push(a,b,start_sample=1)
    with pytest.raises(RuntimeError):
        scorer.push(a,b)
    scorer.reset()
    for i in range(0,len(a),640):
        clock = iter([i/128+5, i/128+6])
        d, = scorer.push_live(a[i:i+640], b[i:i+640], start_sample=i, clock=lambda: next(clock))
        assert not d.proposal
    scorer.reset()
    assert scorer.next_sample == scorer.pending_samples == 0
    assert scorer.push(a[:640],b[:640])[0].reason == "warmup"
    with pytest.raises(ValueError):
        StreamOptions(preroll_s=-1)
    with pytest.raises(TypeError):
        StreamOptions(mapping=True)


def test_stage_tail_and_invalid():
    pytest.importorskip("lightgbm")
    from misleep.staging import stage
    a,b = signals(seconds=133)
    a[:640] = 0
    states, scores = stage(a,b,128)
    assert states[:5] == [4]*5 and states[-3:] == [4]*3
    assert len(states)==133 and len(scores)==26 and np.isnan(scores[0])
    assert min(scores[1:]) >= 1/3
    with pytest.raises(ValueError):
        stage(a, b[:-1280], 128)


def test_gui_undo_auto_state_event_and_save(fresh_config, monkeypatch, tmp_path):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QMessageBox, QFileDialog
    from misleep.gui.main_window import MainWindow
    from misleep.gui.dialogs import AutoStageLightGBMDialog
    from misleep.data import MiAnnotation
    import misleep.staging as st
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    win = MainWindow()
    a,b = signals()
    win.midata = SimpleNamespace(signals=[a,b],channels=["a","b"],sf=[128,128],time="20241204-00:00:00")
    win.mianno = MiAnnotation([4]*130)
    win._reset_history()
    win.anno_path = str(tmp_path/"label.txt")
    for f in ("plot_signals","plot_hypo","replot_sleep_state_bg"):
        monkeypatch.setattr(win,f,lambda *a,**k: None)
    win.menuTools.setEnabled(True)
    win.show()
    win.activateWindow()
    app.processEvents()
    win.start_end = [3, 7]
    win.append_sleep_state(2)
    assert win.mianno.sleep_state[3:7]==[2]*4
    QTest.keyClick(win, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert win.mianno.sleep_state==[4]*130
    QTest.keyClick(win, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
    assert win.mianno.sleep_state[3:7]==[2]*4
    dialog = AutoStageLightGBMDialog(win)
    dialog.closed = False
    monkeypatch.setattr(dialog,"exec",lambda: None)
    monkeypatch.setattr(win,"_ensure_dialog",lambda *a: dialog)
    monkeypatch.setattr(st,"stage",lambda *a,**k: ([3]*130,np.ones(26)))
    win.auto_stage_LightGBM()
    assert win.mianno.sleep_state[:8]==[3]*3+[2]*4+[3]
    assert win.mianno._auto_offset == 0
    win.auto_save()
    assert not (tmp_path/"label.txt").exists()
    win.undo_action.trigger()
    assert win.mianno.sleep_state[:8]==[4]*3+[2]*4+[4]
    assert win.mianno._auto_conf is None
    win.redo_action.trigger()
    assert len(win.mianno._auto_conf)==26
    old = win._snapshot("marker")
    win.mianno.marker.append([7, "test"])
    win._remember(old)
    win.undo_action.trigger()
    assert win.mianno.marker==[]
    win.start_end = [128,140]
    win.append_sleep_state(1)
    assert len(win.mianno.sleep_state)==130 and not win.redo_action.isEnabled()
    assert win.save_anno() and win.is_saved
    win.mianno = MiAnnotation([4]*130)
    win.restore_annotation()
    assert win.mianno.sleep_state==[4]*130 and not win.undo_action.isEnabled()
    win.anno_path = ""
    win.is_saved = False
    monkeypatch.setattr(QFileDialog,"getSaveFileName",lambda *a: ("",""))
    monkeypatch.setattr(QMessageBox,"question",lambda *a: QMessageBox.StandardButton.Yes)
    assert not win.close()
    win.is_saved = True
    win.close()


def test_failed_write_keeps_original(tmp_path, monkeypatch, midata, mianno):
    from misleep.io.annotation import save_misleep_anno
    import os
    p = tmp_path/"anno.txt"
    p.write_text("old")
    def fail(*args):
        raise OSError("simulated storage error")
    monkeypatch.setattr(os,"replace",fail)
    with pytest.raises(OSError):
        save_misleep_anno(mianno,midata,p)
    assert p.read_text()=="old" and list(tmp_path.iterdir())==[p]


def test_real_window_lightgbm_and_undo(fresh_config, monkeypatch):
    pytest.importorskip("lightgbm")
    from pathlib import Path
    from PySide6.QtWidgets import QApplication, QMessageBox
    from misleep.gui.main_window import MainWindow
    from misleep.gui.dialogs import AutoStageLightGBMDialog
    app = QApplication.instance() or QApplication([])
    errors = []
    for kind in ["critical", "about", "information"]:
        monkeypatch.setattr(QMessageBox, kind, lambda *args: errors.append(args[-1]))
    window = MainWindow()
    window.open_data(str(Path(__file__).parent/"data"/"10mins_example_mat.mat"))
    window.show()
    app.processEvents()
    before = list(window.mianno.sleep_state)
    assert [a.text() for a in window.menuAuto_Stage.actions()] == ["LightGBM"]
    dialog = AutoStageLightGBMDialog(window)
    def accept():
        dialog.EEGSiteCombox.setCurrentIndex(0)
        dialog.UseEMGCheckbox.setChecked(True)
        dialog.UseACCCheckbox.setChecked(False)
        dialog.SaveAnnoCheckbox.setChecked(False)
        dialog.closed = False
    monkeypatch.setattr(dialog,"exec",accept)
    monkeypatch.setattr(window,"_ensure_dialog",lambda *args: dialog)
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    window.activateWindow()
    app.processEvents()
    QTest.keyClick(window, Qt.Key.Key_F8)
    assert not window._pending_auto
    QTest.keyClick(window, Qt.Key.Key_L, Qt.KeyboardModifier.ControlModifier)
    app.processEvents()
    assert window._pending_auto, errors
    assert window._hypo_conf_mode and window.mianno.sleep_state != before
    assert window.hypo_conf_ax.lines[0].get_xdata()[0] == 2.5
    window.undo_action.trigger()
    assert not window._hypo_conf_mode and window.mianno.sleep_state == before
    window.redo_action.trigger()
    assert window._hypo_conf_mode
    window.is_saved = True
    window.close()

@pytest.mark.parametrize("hours,step", [(1, 1), (24, 60)])
def test_confidence_view_uses_raw_scores(hours, step):
    from matplotlib.figure import Figure
    from misleep.gui.confidence_view import plot_confidence
    import numpy as np
    scores = np.ones(hours*720)
    scores[0],scores[2],scores[-1] = .7, np.nan, .2
    before = scores.copy()
    ax = Figure().subplots()
    plot_confidence(ax, scores, 0, hours*3600, .8, {"accent":"blue"})
    np.testing.assert_equal(scores,before)
    assert ax.get_xlim()==(0, hours*3600)
    if hours == 1:
        np.testing.assert_equal(ax.lines[0].get_ydata(),scores)
        assert len(ax.lines[0].get_xdata()) == 720
    else:
        bars = ax.containers[0]
        assert len(bars)==288
        assert bars[0].get_height()==pytest.approx(1/59)
        assert bars[-1].get_height()==pytest.approx(1/60)
        assert bars[0].get_width()==300


def test_stream_strict_default_waits_for_evidence():
    pytest.importorskip("lightgbm")
    from misleep.staging import StreamOptions, replay_features, extract_features
    a, b = signals(seconds=1000)
    results = replay_features(extract_features(a, b, 128),
                              options=StreamOptions(threshold=.01,stable=1))
    assert all(not d.proposal for d in results)
    assert any(d.label != 4 for d in results)

def test_confidence_click_and_hover():
    from misleep.gui.main_window import MainWindow
    ax = object()
    scores = np.ones(17280)
    scores[75] = .42
    scores[81] = .67
    scores[64] = np.nan
    messages, times = [], []
    win = SimpleNamespace(hypo_ax=object(), hypo_conf_ax=ax, _hypo_conf_mode=True,
        total_seconds=86400, mianno=SimpleNamespace(_auto_conf=scores,_auto_offset=0.),
        _auto_stage_conf_threshold=.8, redraw_all=lambda second: times.append(second),
        statusBar=lambda: SimpleNamespace(showMessage=lambda msg, ms: messages.append(msg)))
    e = SimpleNamespace(inaxes=ax, xdata=400.)
    MainWindow.click_hypo(win, e)
    MainWindow._confidence_hover(win, e)
    assert times==[375] and "Low 2/59" in messages[-1] and "Missing 1" in messages[-1]
    e.inaxes=win.hypo_ax
    MainWindow.click_hypo(win, e)
    assert times[-1]==400


def test_parietal_api_end_to_end():
    pytest.importorskip("lightgbm")
    from misleep.staging import stage
    from misleep import auto_stage_gbm
    a,b = signals(seconds=3600)
    y, scores = stage(a,b,128)
    other, conf = auto_stage_gbm(a,b,None,128,EEG_channel="P",return_probs=True)
    assert other == y and len(y)==3600 and len(scores)==720
    np.testing.assert_allclose(conf,scores)
