# -*- coding: utf-8 -*-
"""pending_view.py 테스트. 실행: python -m unittest discover -s tests -v"""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pending_view  # noqa: E402


def item(n, **kw):
    base = {
        "source": "Src",
        "category": "llm",
        "title": f"Title {n}",
        "link": f"https://example.com/{n}",
        "summary": f"summary {n}",
        "collected_at": "2026-11-10T03:00:00+00:00",
    }
    base.update(kw)
    return base


class PendingViewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, pending):
        self.state.write_text(json.dumps({"seen": {}, "pending": pending, "published": []},
                                         ensure_ascii=False), encoding="utf-8")

    def run_view(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = pending_view.main(["--state", str(self.state), *argv])
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def item_lines(output):
        return [l for l in output.splitlines() if l.split(" | ")[0].isdigit()]

    def test_index_line_count_and_fixed_numbers(self):
        pending = [item(i) for i in range(1, 6)]
        pending[3]["category"] = "design"
        pending[4]["collected_at"] = "2026-11-14T03:00:00+00:00"
        self.write(pending)

        code, out, _ = self.run_view("--index")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(pending_view.WARNING))
        lines = self.item_lines(out)
        self.assertEqual(len(lines), 5)
        self.assertEqual([l.split(" | ")[0] for l in lines], ["1", "2", "3", "4", "5"])
        self.assertIn("총 5건", out)
        self.assertIn("llm 4", out)
        self.assertIn("2026-11-10 12:00 ~ 2026-11-14 12:00", out)  # KST

        # 필터를 걸어도 번호는 pending 순서 그대로
        _, out, _ = self.run_view("--index", "--category", "design")
        self.assertEqual([l.split(" | ")[0] for l in self.item_lines(out)], ["4"])
        _, out, _ = self.run_view("--index", "--since", "2026-11-14")
        lines = self.item_lines(out)
        self.assertEqual([l.split(" | ")[0] for l in lines], ["5"])
        self.assertIn(" | 11-14 | ", lines[0])

        # --index 의 번호와 --show 의 번호가 같은 항목을 가리킨다
        _, out, _ = self.run_view("--show", "4")
        self.assertIn("title: Title 4", out)

    def test_index_title_truncated_and_full_flag(self):
        self.write([item(1, title="x" * 300, full="본문"), item(2)])
        _, out, _ = self.run_view("--index")
        lines = self.item_lines(out)
        title = lines[0].split(" | ")[4]
        self.assertEqual(len(title), pending_view.TITLE_MAX)
        self.assertTrue(lines[0].endswith(" | full"))
        self.assertTrue(lines[1].endswith(" | -"))

    def test_duplicates_grouped(self):
        self.write([
            item(1, title="Big  News Today"),
            item(2, title="big news today", link="https://other.com/a"),   # 제목 같음
            item(3, title="Different", link="https://example.com/1/"),      # 링크 같음
            item(4),
        ])
        _, out, _ = self.run_view("--index")
        lines = self.item_lines(out)
        self.assertEqual([l.split(" | ")[0] for l in lines], ["1", "4"])
        self.assertIn("중복 2건(2,3)", lines[0])
        self.assertIn("중복 묶음 뒤 2건", out)

    def test_show_prefers_full_and_truncates(self):
        self.write([
            item(1, full="F" * 5000, summary="S" * 10),
            item(2, summary="짧은 요약"),
        ])
        code, out, _ = self.run_view("--show", "1,2")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(pending_view.WARNING))
        self.assertIn("본문[full] (전체 5000자 중 2500자)", out)
        self.assertIn("F" * 2500 + "…", out)
        self.assertNotIn("F" * 2501, out)
        self.assertNotIn("SSSSSSSSSS", out)
        self.assertIn("본문[summary]", out)
        self.assertIn("짧은 요약", out)
        self.assertIn("link: https://example.com/1", out)
        self.assertIn("collected_at(KST): 2026-11-10 12:00", out)

        _, out, _ = self.run_view("--show", "1", "--limit", "100")
        self.assertIn("F" * 100 + "…", out)
        self.assertNotIn("F" * 101, out)

    def test_show_rejects_more_than_30(self):
        self.write([item(i) for i in range(1, 41)])
        code, out, err = self.run_view("--show", ",".join(str(i) for i in range(1, 32)))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("30건", err)
        code, out, _ = self.run_view("--show", ",".join(str(i) for i in range(1, 31)))
        self.assertEqual(code, 0)
        self.assertEqual(out.count("===== #"), 30)

    def test_show_missing_and_bad_numbers(self):
        self.write([item(1)])
        code, out, _ = self.run_view("--show", "1,9")
        self.assertEqual(code, 0)
        self.assertIn("없는 번호: 9", out)
        code, _, err = self.run_view("--show", "1,abc")
        self.assertEqual(code, 2)

    def test_empty_pending_and_missing_state(self):
        code, out, _ = self.run_view("--index")          # state.json 없음
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "pending 없음")
        self.write([])
        for argv in (["--index"], ["--show", "1"]):
            code, out, _ = self.run_view(*argv)
            self.assertEqual(code, 0)
            self.assertEqual(out.strip(), "pending 없음")

    def test_control_characters_removed(self):
        self.write([item(1,
                         title="Bad\x1b[31mTitle\x00‮evil\nline",
                         full="첫 줄\x07\n\n\n\n둘째​ 줄\x1b",
                         link="https://example.com/\x00x")])
        _, out, _ = self.run_view("--index")
        line = self.item_lines(out)[0]
        self.assertIn("Bad[31mTitleevil line", line)
        _, out, _ = self.run_view("--show", "1")
        for bad in ("\x1b", "\x00", "\x07", "‮", "​"):
            self.assertNotIn(bad, out)
        self.assertIn("첫 줄\n\n둘째 줄", out)
        self.assertIn("link: https://example.com/x", out)


if __name__ == "__main__":
    unittest.main()
