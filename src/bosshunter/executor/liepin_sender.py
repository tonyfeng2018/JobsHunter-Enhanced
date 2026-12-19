"""Liepin delivery adapter - auto-send greetings on liepin.com job pages.

Mirrors the BOSS sender contract: returns (result_dict, target_id_or_None)
where result_dict contains success/error/history_detail/skip_backoff keys so
the shared throttle, backoff and report pipeline stays platform-agnostic.

Live DOM contract (verified 2026-11-10 against a logged-in session):
  * job page chat entry:   a.btn-main (fallback a.btn-chat), text 继续聊/立即沟通
  * chat side drawer:      .im-ui-chat-modal-container (ant-im-modal)
  * message input:         textarea.im-ui-textarea (React controlled, needs
                           native value setter + input event)
  * send button:           button.im-ui-basic-send-btn
"""

from __future__ import annotations

import json
import time

from bosshunter.browser import new_tab, close_tab, evaluate


def _parse_js_result(result) -> dict:
    if not result:
        return {"success": False, "error": "no_response"}
    if isinstance(result, dict):
        return result
    try:
        return json.loads(result)
    except (json.JSONDecodeError, TypeError):
        return {"success": False, "error": "parse_error"}


def _stop_requested(stop_event) -> bool:
    return bool(stop_event and stop_event.is_set())


def _sleep_or_stop(seconds: float, stop_event) -> bool:
    if stop_event:
        if stop_event.is_set():
            return True
        stop_event.wait(seconds)
        return stop_event.is_set()
    time.sleep(seconds)
    return False

# 猎聘侧的岗位失效文案（与 BOSS 的 JOB_CLOSED_MARKERS 合并使用）
LIEPIN_CLOSED_MARKERS = (
    "职位已失效", "该职位已失效", "职位不存在", "职位已结束",
    "该职位已关闭", "已下线", "无法访问该职位",
)

LIEPIN_LOGIN_HINTS = ("扫码登录", "密码登录", "立即登录", "登录猎聘")

_MAX_GREETING_CHARS = 220  # 猎聘打招呼输入框的长度上限保护


def _fill_js(greeting: str) -> str:
    payload = json.dumps(greeting[:_MAX_GREETING_CHARS], ensure_ascii=False)
    return f"""
    (() => {{
        const ta = document.querySelector('textarea.im-ui-textarea');
        if (!ta) return JSON.stringify({{success: false, error: 'no_chat_input'}});
        const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
        setter.call(ta, {payload});
        ta.dispatchEvent(new Event('input', {{bubbles: true}}));
        return JSON.stringify({{success: true, length: ta.value.length}});
    }})()
    """


def _wait_for_textarea(target_id: str, stop_event, attempts: int = 30) -> bool:
    check = """
    (() => {
        const ta = document.querySelector('textarea.im-ui-textarea');
        return JSON.stringify({visible: !!(ta && ta.offsetParent !== null)});
    })()
    """
    for _ in range(attempts):
        if _stop_requested(stop_event):
            return False
        result = _parse_js_result(evaluate(target_id, check))
        if result.get("visible"):
            return True
        time.sleep(1)
    return False


def _click_chat_entry(target_id: str) -> bool:
    js = """
    (() => {
        const btn = document.querySelector('a.btn-main')
            || document.querySelector('a.btn-chat')
            || [...document.querySelectorAll('a, button')].find(el => {
                const t = (el.innerText || '').trim();
                return t === '立即沟通' || t === '继续聊' || t === '打招呼';
            });
        if (!btn) return JSON.stringify({clicked: false});
        btn.click();
        return JSON.stringify({clicked: true, text: (btn.innerText || '').trim()});
    })()
    """
    result = _parse_js_result(evaluate(target_id, js))
    return bool(result.get("clicked"))


def _page_state(target_id: str) -> dict:
    js = f"""
    (() => {{
        const text = document.body ? document.body.innerText : '';
        const closed = {json.dumps(list(LIEPIN_CLOSED_MARKERS), ensure_ascii=False)};
        const loginHints = {json.dumps(list(LIEPIN_LOGIN_HINTS), ensure_ascii=False)};
        const chatEntry = document.querySelector('a.btn-main, a.btn-chat');
        return JSON.stringify({{
            url: location.href,
            closed: closed.some(m => text.includes(m)),
            needLogin: loginHints.some(m => text.includes(m)) && !text.includes('你好，'),
            hasChatEntry: !!chatEntry,
            chatEntryText: chatEntry ? (chatEntry.innerText || '').trim() : ''
        }});
    }})()
    """
    return _parse_js_result(evaluate(target_id, js))


def _send_message(target_id: str) -> dict:
    js = """
    (() => {
        const btn = document.querySelector('button.im-ui-basic-send-btn');
        if (!btn) return JSON.stringify({success: false, error: 'no_send_button'});
        if (btn.disabled) return JSON.stringify({success: false, error: 'send_disabled'});
        btn.click();
        return JSON.stringify({success: true});
    })()
    """
    return _parse_js_result(evaluate(target_id, js))


def _verify_sent(target_id: str, greeting: str) -> dict:
    needle = greeting[:30].replace("\n", " ")
    js = f"""
    (() => {{
        const modal = document.querySelector('.im-ui-chat-modal-container');
        if (!modal) return JSON.stringify({{sent: false, reason: 'no_modal'}});
        const text = (modal.innerText || '').replace(/\\s+/g, ' ');
        return JSON.stringify({{sent: text.includes({json.dumps(needle, ensure_ascii=False)})}});
    }})()
    """
    return _parse_js_result(evaluate(target_id, js))


def send_liepin_greeting_once(job: dict, greeting: str, throttle_config: dict) -> tuple[dict, str | None]:
    stop_event = throttle_config.get("_workbench_stop_event")
    target_id = new_tab(job["url"], background=True)
    if not target_id:
        return {"success": False, "error": "open_page_failed", "history_detail": "无法打开猎聘职位页", "skip_backoff": True}, None

    if _sleep_or_stop(8, stop_event):
        close_tab(target_id)
        return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}, None

    state = _page_state(target_id)
    if state.get("closed"):
        close_tab(target_id)
        return {"success": False, "error": "job_page_unavailable", "history_detail": "猎聘岗位已关闭或下架", "skip_backoff": True}, None
    if state.get("needLogin"):
        close_tab(target_id)
        return {"success": False, "error": "liepin_login_required", "history_detail": "猎聘登录态失效，请在浏览器中重新登录猎聘", "skip_backoff": True}, None

    if not _click_chat_entry(target_id):
        state = _page_state(target_id)
        close_tab(target_id)
        if state.get("closed"):
            return {"success": False, "error": "job_page_unavailable", "history_detail": "猎聘岗位已关闭或下架", "skip_backoff": True}, None
        return {"success": False, "error": "no_chat_button", "history_detail": "猎聘页面未找到沟通按钮", "skip_backoff": True}, None

    if not _wait_for_textarea(target_id, stop_event):
        close_tab(target_id)
        return {"success": False, "error": "no_chat_input", "history_detail": "猎聘聊天输入框未出现", "skip_backoff": True}, None

    fill = _parse_js_result(evaluate(target_id, _fill_js(greeting)))
    if not fill.get("success"):
        close_tab(target_id)
        return {"success": False, "error": fill.get("error", "fill_failed"), "history_detail": "猎聘输入框填充失败", "skip_backoff": True}, None

    if _sleep_or_stop(1.5, stop_event):
        close_tab(target_id)
        return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}, None

    send_result = _send_message(target_id)
    if not send_result.get("success"):
        close_tab(target_id)
        return {
            "success": False,
            "error": send_result.get("error", "send_failed"),
            "history_detail": f"猎聘发送失败: {send_result.get('error', 'unknown')}",
            "skip_backoff": False,
        }, None

    if _sleep_or_stop(3, stop_event):
        close_tab(target_id)
        return {"success": False, "error": "stopped", "history_detail": "用户已请求停止", "skip_backoff": True}, None

    verify = _verify_sent(target_id, greeting)
    if verify.get("sent"):
        close_tab(target_id)
        return {"success": True}, None

    # 二次确认：弹层可能重渲染，再等 3 秒核验一次
    time.sleep(3)
    verify2 = _verify_sent(target_id, greeting)
    sent_ok = bool(verify2.get("sent"))
    close_tab(target_id)
    if sent_ok:
        return {"success": True}, None
    return {
        "success": False,
        "error": "liepin_send_unverified",
        "history_detail": "猎聘消息发送后未能确认出现在会话中（可能仍已送达，请人工核对）",
        "skip_backoff": False,
    }, None
