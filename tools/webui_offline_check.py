# -*- coding: utf-8 -*-
"""webview_gui 后端离线自测（不开窗口，不起全局热键钩子）。"""
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP_DATA = tempfile.mkdtemp(prefix="webui_check_")
os.environ["AUTOTYPER_DATA_DIR"] = _TMP_DATA
sys.path.insert(0, ROOT)

from autotyper.webview_gui import WebUIBackend  # noqa: E402

failures = []
checks = 0


def check(name, cond, detail=""):
    global checks
    checks += 1
    print("[%s] %s%s" % ("PASS" if cond else "FAIL", name, (" — " + detail) if detail else ""))
    if not cond:
        failures.append(name)


b = WebUIBackend(smoke=True)

# 1. bootstrap 结构
boot = b.bootstrap()
check("bootstrap 含 steps", isinstance(boot.get("steps"), list) and len(boot["steps"]) == 3,
      "共 %d 层" % len(boot.get("steps", [])))
check("bootstrap 含全部配置节", all(boot.get(k) for k in
      ("timing", "human", "hotkeys_cfg", "behavior", "safety", "source", "lock")))
check("bootstrap 含热键与示例文本", boot.get("hotkeys", {}).get("start") == "down"
      and bool(boot.get("habits_sample_text")))

# 2. 状态 + 事件流（Python→JS 不做 evaluate_js 推送，全靠轮询拉取）
st = b.status_payload()
check("status 有 state/percent", "state" in st and "percent" in st)
res = b.get_status(0)
base_seq = 0
check("get_status 返回事件列表", isinstance(res.get("events"), list))
b.hint("测试提示一")
res = b.get_status(base_seq)
evs = res.get("events") or []
check("hint 走事件流", any(ev.get("type") == "hint" and ev.get("data") == "测试提示一" for ev in evs),
      "events=%d" % len(evs))
if evs:
    base_seq = evs[-1]["seq"]
res = b.get_status(base_seq)
check("事件按 seq 增量拉取", not any(ev.get("type") == "hint" and ev.get("data") == "测试提示一"
                                  for ev in (res.get("events") or [])))

# 3. 保存楼层（改第 1 层文本）
steps = [{"name": "新第一层", "text": "print('hello webui')"},
         {"name": "第 2 层", "text": "x=1"}]
res = b.save_steps(steps)
check("save_steps ok", res.get("ok") and res.get("count") == 2, res.get("hint", ""))
saved = json.load(open(b.cfg.path, encoding="utf-8"))
check("楼层写入 config", saved["steps"][0]["name"] == "新第一层")
check("引擎文本已重载", b.engine.status().get("total_segments") == 2)

# 4. set_field（timing / behavior / source 三类生效路径）
res = b.set_field("timing.char_delay_ms", 66)
check("set_field timing", res.get("ok") and json.load(open(b.cfg.path, encoding="utf-8"))["timing"]["char_delay_ms"] == 66)
res = b.set_field("human.typo_rate", 0.03)
check("set_field percent 原始值", res.get("ok") and json.load(open(b.cfg.path, encoding="utf-8"))["human"]["typo_rate"] == 0.03)
res = b.set_field("behavior.input_mode", "unicode")
saved = json.load(open(b.cfg.path, encoding="utf-8"))
check("set_field input_mode 同步 sink", res.get("ok") and saved["behavior"]["input_mode"] == "unicode"
      and b.sink.input_mode == "unicode")
res = b.set_field("source.auto_enter", False)
check("set_field source 触发重载", res.get("ok"))

# 5. 改键 + 互斥清空
res = b.set_hotkey("start", "9")
check("set_hotkey start=9", res.get("ok") and json.load(open(b.cfg.path, encoding="utf-8"))["hotkeys"]["start_key"] == "9")
res = b.set_hotkey("stop", "9")
cfg_saved = json.load(open(b.cfg.path, encoding="utf-8"))
check("同键互斥：旧键被清空", res.get("ok") and cfg_saved["hotkeys"]["stop_key"] == "9"
      and cfg_saved["hotkeys"]["start_key"] == "", "start=%r" % cfg_saved["hotkeys"]["start_key"])

# 6. 非法键名（模拟输入法乱码）
res = b.set_hotkey("panic", "中")
check("非法键名被拒", res.get("ok") is False)
res = b.clear_hotkey("stop")
check("clear_hotkey", res.get("ok") and json.load(open(b.cfg.path, encoding="utf-8"))["hotkeys"]["stop_key"] == "")
res = b.reset_hotkeys()
cfg_saved = json.load(open(b.cfg.path, encoding="utf-8"))
check("reset_hotkeys 恢复默认", cfg_saved["hotkeys"]["start_key"] == "down" and cfg_saved["hotkeys"]["reset_key"] == "")

# 7. 热键开关 / 演示模式
res = b.set_hotkeys_enabled(False)
check("set_hotkeys_enabled", res.get("ok") and json.load(open(b.cfg.path, encoding="utf-8"))["hotkeys"]["enabled"] is False)
b.set_hotkeys_enabled(True)
res = b.toggle_key_lock(True)
saved = json.load(open(b.cfg.path, encoding="utf-8"))
check("toggle_key_lock 开", res is None and saved["lock_keys"]["enabled"] is True)
b.toggle_key_lock(False)
saved = json.load(open(b.cfg.path, encoding="utf-8"))
check("toggle_key_lock 关", saved["lock_keys"]["enabled"] is False)

# 8. 习惯校准（合成一组按键事件：间隔 ~55ms 的字符 + 2 次退格）
events = []
t = 0.0
text = "hello world, this is a typing sample for calibration test."
for ch in text:
    t += 55.0
    kind = "space" if ch == " " else ("punct" if ch in ",." else "char")
    events.append({"t": t, "kind": kind})
    if ch == "o":
        events.append({"t": t + 400.0, "kind": "backspace"})  # 退格间隔 400ms
        t += 500.0
res = b.habits_analyze(events)
check("habits_analyze ok", res.get("ok") and bool(res.get("compare")), res.get("hint", ""))
check("habits compare 含当前/建议", res.get("ok") and all("current" in r and "suggested" in r for r in res["compare"]))
res2 = b.habits_apply(res["profile"])
saved = json.load(open(b.cfg.path, encoding="utf-8"))
check("habits_apply 写回 timing", res2.get("ok") and saved["timing"]["char_delay_ms"] >= 20,
      "char_delay=%s" % saved["timing"]["char_delay_ms"])
check("habits 记录校准时间", bool(saved["habits"]["calibrated_at"]))
res = b.habits_clear()
saved = json.load(open(b.cfg.path, encoding="utf-8"))
check("habits_clear", res.get("ok") and not saved["habits"]["calibrated_at"])

# 9. 预览
res = b.dry_run_preview()
check("dry_run_preview", res.get("ok") and len(res.get("lines") or []) >= 1)
res = b.next_segment_preview()
check("next_segment_preview", res.get("ok") and "text" in res)

# 10. 恢复默认
res = b.restore_defaults()
saved = json.load(open(b.cfg.path, encoding="utf-8"))
check("restore_defaults", res.get("ok") and len(saved["steps"]) == 3)

# 11. smoke_ping 普通模式不关窗
check("smoke_ping 返回 OK", b.smoke_ping() == "OK")

# 12. 启动时强制解锁（上次锁着退出，下次启动也绝不自动锁）
b.cfg.set("lock_keys.enabled", True)
b.cfg.save()
b2 = WebUIBackend(smoke=True)
saved = json.load(open(b2.cfg.path, encoding="utf-8"))
check("启动时强制解锁 lock_keys.enabled=false", saved["lock_keys"]["enabled"] is False,
      str(saved["lock_keys"]["enabled"]))

print()
print("=" * 46)
print("离线自测：%s（%d 项检查，%d 项失败）"
      % ("全部通过" if not failures else "失败", checks, len(failures)))
shutil.rmtree(_TMP_DATA, ignore_errors=True)
sys.exit(0 if not failures else 1)
