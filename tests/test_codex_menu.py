import unittest
from unittest.mock import Mock, call, patch

from plannote.detect import codex


class CopyMenuTests(unittest.TestCase):
    main = {"重命名": 1, "复制": 2}
    ready = dict(main, 复制深度链接=3)

    def run_menu(self, snapshots):
        invoke = Mock()
        with patch.object(codex, "time") as clock:
            clock.monotonic.side_effect = (i / 10 for i in range(200))
            codex._open_link_menu(Mock(side_effect=snapshots), 0, invoke)
        return invoke.call_args_list

    def test_hover_then_copy_once(self):
        self.assertEqual(self.run_menu([{}, self.main, self.main, self.ready, self.ready]),
                         [call(0), call(2, hover=True), call(3, command=True)])

    def test_click_when_hover_ignored(self):
        self.assertEqual(self.run_menu([self.main] * 5 + [self.ready] * 2),
                         [call(2, hover=True), call(2, hover=False), call(3, command=True)])

    def test_reuse_open_submenu(self):
        self.assertEqual(self.run_menu([self.ready] * 2), [call(3, command=True)])

    def test_disappearing_link_is_not_clicked(self):
        self.assertEqual(self.run_menu([self.ready, self.main, self.main, self.ready, self.ready]),
                         [call(2, hover=True), call(3, command=True)])

    def test_stop_on_chat_change(self):
        with self.assertRaisesRegex(ValueError, "切换"):
            self.run_menu([self.main, ValueError("切换")])
