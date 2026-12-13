"""Exercise the GTK controls in an isolated display, with no Bluetooth access."""

import os
import time
import unittest


@unittest.skipUnless(os.getenv("REVOCTL_UI_TEST") == "1", "run with xvfb-run and REVOCTL_UI_TEST=1")
class PanelTests(unittest.TestCase):
    def test_user_journey(self):
        from revoctl.__main__ import controller
        self.visit_panel(lambda: controller(True), early_push=False)

    def test_early_veto_keeps_both_apply_buttons_disabled(self):
        from revoctl.controller import Controller
        from tests.test_compact import QueryFixture
        self.visit_panel(lambda: Controller(QueryFixture(), scan_seconds=0, reply_seconds=0),
                         early_push=True)

    def test_real_mode_link_guard_using_only_in_memory_transport(self):
        from revoctl.controller import Controller
        from revoctl.demo import Demo
        self.visit_panel(lambda: Controller(Demo(), scan_seconds=0), early_push=False, guard=True)

    def visit_panel(self, factory, *, early_push, guard=False):
        from revoctl.ui import Gio, GLib, Gtk, Panel

        app_id = "io.github.revoctl.TestVeto" if early_push else "io.github.revoctl.TestJourney"
        if guard:
            app_id = "io.github.revoctl.TestLinkGuard"
        app = Gtk.Application(application_id=app_id,
                              flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.assertTrue(app.register(None))
        panel = Panel(app, factory, not guard)
        panel.window.present()

        def settle(predicate=lambda: True):
            start = time.monotonic()
            while time.monotonic() - start < 3:
                GLib.MainContext.default().iteration(False)
                if predicate() and not panel.busy:
                    return
                time.sleep(0.01)
            self.fail("GTK action did not settle")

        def click(widget):
            self.assertTrue(widget.get_sensitive())
            widget.emit("clicked")
            settle()

        try:
            self.assertFalse(panel.fan_apply.get_sensitive())
            click(panel.scan)
            self.assertEqual(len(panel.devices), 2)
            self.assertFalse(panel.link.get_sensitive())
            panel.picker.set_selected(2)
            click(panel.link)
            if guard:
                io = panel.session.io

                def answer(accept=False):
                    question = panel.dialog
                    self.assertIsNotNone(question)
                    self.assertEqual(question.get_default_widget(),
                                     question.get_widget_for_response(Gtk.ResponseType.CANCEL))
                    self.assertIn("水冷循环", question.get_property("secondary-text"))
                    question.response(Gtk.ResponseType.ACCEPT if accept else Gtk.ResponseType.CANCEL)
                    settle()

                answer()
                self.assertNotIn("Connect", io.actions)
                click(panel.link)
                answer(True)
                self.assertEqual(io.actions.count("Connect"), 1)
                self.assertIn("蓝牙通信已建立，泵运行未确认", panel.feedback.get_text())
                self.assertEqual(panel.metrics[0].get_text(), "通信已建立")
                self.assertEqual(panel.metrics[2].get_text(), "未知")
                click(panel.link)
                answer()
                panel.window.close()
                answer()
                self.assertNotIn("Disconnect", io.actions)
                self.assertIsNotNone(panel.device)
                click(panel.link)
                answer(True)
                self.assertEqual(io.actions.count("Disconnect"), 1)
                click(panel.link)
                self.assertEqual(io.actions.count("Connect"), 1)
                # Close before the worker has delivered its second Connect result.
                panel.dialog.response(Gtk.ResponseType.ACCEPT)
                self.assertTrue(panel.connecting)
                panel.window.close()
                answer(True)
                settle(lambda: not panel.window.get_visible())
                self.assertEqual(io.actions.count("Disconnect"), 2)
                self.assertEqual(io.writes, [])
                return
            self.assertIsNone(panel.dialog)
            self.assertEqual(panel.session.io.writes, [])
            self.assertFalse(panel.light_apply.get_sensitive())
            click(panel.read)
            self.assertEqual(panel.state.version, "2.0.0.4")
            if early_push:
                self.assertIs(panel.state.flow, False)
                self.assertIn("泵状态未知", panel.feedback.get_text())
                self.assertFalse(panel.fan_apply.get_sensitive())
                self.assertFalse(panel.light_apply.get_sensitive())
                self.assertEqual(panel.session.io.writes, [b"sw"])
                click(panel.link)
                return
            self.assertTrue(panel.state.flow)
            self.assertTrue(panel.fan_apply.get_sensitive())
            if os.getenv("REVOCTL_VISUAL_TEST") == "1":
                for _ in range(100):
                    GLib.MainContext.default().iteration(False)
                    time.sleep(0.02)
            click(panel.fan_apply)
            panel.dialog.response(Gtk.ResponseType.CANCEL)
            settle()
            self.assertEqual(len(panel.session.io.writes), 2)
            panel.levels[2].set_active(True)
            click(panel.fan_apply)
            panel.dialog.response(Gtk.ResponseType.ACCEPT)
            settle()
            self.assertEqual(panel.session.io.writes[-1], bytes.fromhex("fe1b0164000000ef"))
            panel.color.set_text("invalid")
            self.assertFalse(panel.light_apply.get_sensitive())
            panel.modes[1].set_active(True)
            click(panel.swatches[2])
            click(panel.light_apply)
            panel.dialog.response(Gtk.ResponseType.ACCEPT)
            settle()
            self.assertEqual(panel.session.io.writes[-1], bytes.fromhex("fe1e01b892ff01ef"))
            panel.session.io.receive(bytes.fromhex("fe310001000000ef"))
            panel.monitor()
            settle()
            self.assertFalse(panel.fan_apply.get_sensitive())
            self.assertFalse(panel.light_apply.get_sensitive())
            click(panel.link)
            self.assertIsNone(panel.device)
            self.assertFalse(panel.read.get_sensitive())
            self.assertEqual(panel.session.io.actions[-2:], ["StopNotify", "Disconnect"])
        finally:
            if not panel.closing:
                panel.shutdown()
            settle(lambda: not panel.window.get_visible())
