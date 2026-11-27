"""HELM's app window: a native NSWindow hosting ui/app.html in a WKWebView.

Bridge:
  page → Python: window.webkit.messageHandlers.helm.postMessage({id, method, args})
  Python → page: helm._resolve(id, {ok, result|error})  and  helm._emit(event, data)
All JS evaluation happens on the main thread (AppHelper.callAfter).

While the window is open HELM shows a Dock icon (regular app); when it closes,
HELM goes back to living in the menu bar.
"""
from __future__ import annotations

import json
import logging
from importlib import resources

import objc
from AppKit import (NSApplication, NSApplicationActivationPolicyAccessory, NSApplicationActivationPolicyRegular,
                    NSBackingStoreBuffered, NSMakeRect, NSMakeSize, NSWindow, NSWindowStyleMaskClosable,
                    NSWindowStyleMaskFullSizeContentView, NSWindowStyleMaskMiniaturizable,
                    NSWindowStyleMaskResizable, NSWindowStyleMaskTitled, NSWindowTitleHidden)
from Foundation import NSObject
from PyObjCTools import AppHelper
from WebKit import WKUserContentController, WKWebView, WKWebViewConfiguration

log = logging.getLogger("helm")
WKScriptMessageHandler = objc.protocolNamed("WKScriptMessageHandler")
NSWindowDelegate = objc.protocolNamed("NSWindowDelegate")


class _Bridge(NSObject, protocols=[WKScriptMessageHandler]):
    def initWithHandler_(self, handler):
        self = objc.super(_Bridge, self).init()
        self.handler = handler
        return self

    def userContentController_didReceiveScriptMessage_(self, controller, message):
        try:
            self.handler(message.body())
        except Exception:  # a UI handler bug must never crash the app
            log.exception("ui message failed")


class _Delegate(NSObject, protocols=[NSWindowDelegate]):
    def initWithOnClose_(self, on_close):
        self = objc.super(_Delegate, self).init()
        self.on_close = on_close
        return self

    def windowWillClose_(self, note):
        if self.on_close:
            self.on_close()


def _to_py(v):
    """WebKit message bodies are Foundation objects (NSDictionary, NSArray, NSNumber,
    NSString, NSNull), possibly nested. Convert them recursively to plain Python."""
    from Foundation import NSArray, NSDictionary, NSNull, NSNumber, NSString
    if v is None or isinstance(v, NSNull):
        return None
    if isinstance(v, (dict, NSDictionary)):
        return {str(k): _to_py(v[k]) for k in v}
    if isinstance(v, (list, tuple, NSArray)):
        return [_to_py(x) for x in v]
    if isinstance(v, bool):
        return v
    if isinstance(v, NSNumber):
        # JS booleans arrive as NSNumber too; objCType 'c' / 'B' marks a BOOL
        if v.objCType() in (b"c", "c", b"B", "B"):
            return bool(v.boolValue())
        f = float(v.doubleValue())
        return int(f) if f.is_integer() else f
    if isinstance(v, (str, NSString)):
        return str(v)
    if isinstance(v, (int, float)):
        return v
    return str(v)


class AppWindow:
    def __init__(self, api_factory, on_close=None, size=(1040, 720)):
        cfg = WKWebViewConfiguration.alloc().init()
        ucc = WKUserContentController.alloc().init()
        self._bridge = _Bridge.alloc().initWithHandler_(self._on_message)
        ucc.addScriptMessageHandler_name_(self._bridge, "helm")
        cfg.setUserContentController_(ucc)
        style = (NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable
                 | NSWindowStyleMaskResizable | NSWindowStyleMaskFullSizeContentView)
        self.window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, *size), style, NSBackingStoreBuffered, False)
        self.window.setTitle_("HELM")
        self.window.setTitlebarAppearsTransparent_(True)
        self.window.setTitleVisibility_(NSWindowTitleHidden)
        self.window.setMinSize_(NSMakeSize(860, 600))
        self.window.setReleasedWhenClosed_(False)
        self._delegate = _Delegate.alloc().initWithOnClose_(self._closed)
        self.window.setDelegate_(self._delegate)
        self.web = WKWebView.alloc().initWithFrame_configuration_(NSMakeRect(0, 0, *size), cfg)
        self.window.setContentView_(self.web)
        self.window.center()
        self._on_close = on_close
        self.is_open = False
        self.api = api_factory(self.emit, self.resolve)
        html = resources.files("helm").joinpath("ui/app.html").read_text(encoding="utf-8")
        self.web.loadHTMLString_baseURL_(html, None)

    # ---- bridge ----------------------------------------------------------------------
    def _on_message(self, msg) -> None:
        msg = _to_py(msg)
        if not isinstance(msg, dict):
            log.warning("ignored malformed ui message")
            return
        args = msg.get("args")
        if not isinstance(args, dict):
            args = {}
        self.api.dispatch(int(msg.get("id") or 0), str(msg.get("method") or ""), args)

    def _js(self, code: str) -> None:
        AppHelper.callAfter(lambda: self.web.evaluateJavaScript_completionHandler_(code, None))

    def resolve(self, call_id: int, result: dict) -> None:
        self._js(f"window.helm && window.helm._resolve({call_id}, {json.dumps(result, default=str)})")

    def emit(self, event: str, data: dict) -> None:
        if self.is_open:
            self._js(f"window.helm && window.helm._emit({json.dumps(event)}, {json.dumps(data, default=str)})")

    # ---- lifecycle ---------------------------------------------------------------------
    def show(self, route: str | None = None) -> None:
        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(NSApplicationActivationPolicyRegular)  # Dock icon while open
        app.activateIgnoringOtherApps_(True)
        self.window.makeKeyAndOrderFront_(None)
        self.is_open = True
        self.emit("window_shown", {})   # the page missed events while closed: let it re-sync
        if route:
            self.emit("navigate", {"route": route})

    def _closed(self) -> None:
        self.is_open = False
        NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        if self._on_close:
            self._on_close()
