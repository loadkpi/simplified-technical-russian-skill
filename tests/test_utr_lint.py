import contextlib
import io
import time
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import utr_lint


class MainTest(unittest.TestCase):
    def test_missing_file_returns_read_error(self):
        stderr = io.StringIO()
        stdout = io.StringIO()

        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            result = utr_lint.main(["missing-file.md", "--fail-on", "never"])

        self.assertEqual(result, 2)
        self.assertIn("Файл не прочитан", stderr.getvalue())

    @unittest.skipIf(os.name != "posix" or os.geteuid() == 0,
                     "нужны права POSIX и запуск не от root")
    def test_unreadable_directory_returns_read_error(self):
        root = tempfile.mkdtemp()
        closed = os.path.join(root, "closed")
        os.mkdir(closed)
        with open(os.path.join(closed, "doc.md"), "w", encoding="utf-8") as handle:
            handle.write("Текст.\n")
        os.chmod(closed, 0o000)
        try:
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                result = utr_lint.main([root, "--fail-on", "never"])
            self.assertEqual(result, 2)
            self.assertIn("Каталог не прочитан", stderr.getvalue())
        finally:
            os.chmod(closed, 0o755)
            shutil.rmtree(root)

    def test_walk_error_returns_read_error(self):
        def fail_walk(path, onerror):
            onerror(PermissionError(13, "Permission denied", path))
            return []

        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(utr_lint.os, "walk", side_effect=fail_walk):
                with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                    result = utr_lint.main([root, "--fail-on", "never"])

        self.assertEqual(result, 2)
        self.assertIn("Каталог не прочитан", stderr.getvalue())
        self.assertIn(root, stderr.getvalue())

    def test_readable_file_returns_success(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", encoding="utf-8") as handle:
            handle.write("Проверьте файл.\n")
            handle.flush()
            with contextlib.redirect_stdout(io.StringIO()):
                result = utr_lint.main([handle.name])

        self.assertEqual(result, 0)


class InputSafetyTest(unittest.TestCase):
    """Недоверенный ввод: глоссарий, событие хука, файлы."""

    def _run(self, argv, stdin_text=""):
        stderr = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin_text)):
            with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                result = utr_lint.main(argv)
        return result, stderr.getvalue()

    def _glossary(self, content):
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8",
                                         delete=False) as handle:
            handle.write(content)
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_glossary_not_object_returns_two(self):
        path = self._glossary("[]")
        result, stderr = self._run(["README.md", "--lexicon", path])
        self.assertEqual(result, 2)
        self.assertIn("Глоссарий не прочитан", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_glossary_bad_section_returns_two(self):
        path = self._glossary('{"terms": {"БД": 5}}')
        result, stderr = self._run(["README.md", "--lexicon", path])
        self.assertEqual(result, 2)
        self.assertIn("синонимы термина", stderr)

    def test_glossary_broken_json_returns_two(self):
        path = self._glossary("{")
        result, stderr = self._run(["README.md", "--lexicon", path])
        self.assertEqual(result, 2)
        self.assertNotIn("Traceback", stderr)

    def test_glossary_string_term_is_one_synonym(self):
        glossary = utr_lint.Glossary.load(self._glossary('{"terms": {"сервер": "сервак"}}'))
        self.assertEqual(glossary.terms, {"сервер": ["сервак"]})

    def test_glossary_empty_allow_dropped(self):
        glossary = utr_lint.Glossary.load(self._glossary('{"allow": {"words": ["", "кэш"]}}'))
        self.assertEqual(glossary.allow, ["кэш"])

    def test_hook_list_payload_is_silent(self):
        self.assertEqual(self._run(["--hook"], "[]")[0], 0)

    def test_hook_null_payload_is_silent(self):
        self.assertEqual(self._run(["--hook"], "null")[0], 0)

    def test_hook_string_tool_input_is_silent(self):
        self.assertEqual(self._run(["--hook"], '{"tool_input": "x"}')[0], 0)

    @unittest.skipIf(os.name != "posix", "нужен POSIX для mkfifo")
    def test_directory_skips_fifo(self):
        with tempfile.TemporaryDirectory() as root:
            os.mkfifo(os.path.join(root, "pipe.md"))
            with open(os.path.join(root, "doc.md"), "w", encoding="utf-8") as handle:
                handle.write("Текст.\n")
            self.assertEqual(list(utr_lint.iter_files([root])),
                             [os.path.join(root, "doc.md")])

    @unittest.skipIf(os.name != "posix", "нужны символьные ссылки POSIX")
    def test_directory_skips_symlink(self):
        with tempfile.TemporaryDirectory() as root:
            target = os.path.join(root, "real.md")
            with open(target, "w", encoding="utf-8") as handle:
                handle.write("Текст.\n")
            os.symlink(target, os.path.join(root, "link.md"))
            self.assertEqual(list(utr_lint.iter_files([root])), [target])

    def test_oversized_file_returns_two(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8") as handle:
            handle.write("Текст.\n" * 100)
            handle.flush()
            with mock.patch.object(utr_lint, "MAX_FILE_BYTES", 10):
                result, stderr = self._run([handle.name, "--fail-on", "never"])
        self.assertEqual(result, 2)
        self.assertIn("файл больше", stderr)


class PerformanceTest(unittest.TestCase):
    """Защита от возврата квадратичных мест."""

    def test_prepare_markdown_stays_linear(self):
        start = time.monotonic()
        utr_lint.prepare_markdown(["<!--" * 16000])
        self.assertLess(time.monotonic() - start, 2.0)

    def test_html_comment_and_link_stripped(self):
        units = utr_lint.prepare_markdown(["Текст <!-- скрыто --> и [ссылка](https://e)."])
        self.assertEqual(units[0][1], "Текст   и ссылка.")

    def test_line_at_is_logarithmic(self):
        offsets = [(i * 10, i + 1) for i in range(20000)]
        start = time.monotonic()
        for position in range(0, 200000, 10):
            utr_lint.line_at(offsets, position, 1)
        self.assertLess(time.monotonic() - start, 2.0)

    def test_line_at_returns_previous_line(self):
        offsets = [(0, 1), (10, 2), (25, 5)]
        self.assertEqual(utr_lint.line_at(offsets, 0, 9), 1)
        self.assertEqual(utr_lint.line_at(offsets, 12, 9), 2)
        self.assertEqual(utr_lint.line_at(offsets, 30, 9), 5)

    def test_lexicon_prefilter_keeps_findings(self):
        sentences = ["Проверьте файл.", "Осуществите проверку.",
                     "В настоящее время сервис работает.", "Кэш очищен."]
        linter = utr_lint.Linter()
        with_filter = [f.rule for s in sentences
                       for f in linter.check_document("x.md", [(1, s, True)])]
        linter.lexicon_prefilter = None
        without = [f.rule for s in sentences
                   for f in linter.check_document("x.md", [(1, s, True)])]
        self.assertEqual(sorted(with_filter), sorted(without))
        self.assertTrue(with_filter)


class CleanlinessTest(unittest.TestCase):
    """Поздние проверки, которые раньше молчали или указывали не ту строку."""

    def _codes(self, text, linter=None):
        linter = linter or utr_lint.Linter()
        return [f for f in linter.check_document("x.md", utr_lint.prepare_markdown(text.splitlines()))]

    def test_allow_does_not_silence_sentence_length(self):
        glossary = utr_lint.Glossary(allow=["кэш"])
        long_text = "Кэш " + "слово " * 24 + "конец."
        rules = {f.rule for f in self._codes(long_text, utr_lint.Linter(glossary=glossary))}
        self.assertIn("STR001", rules)

    def test_allow_matches_whole_word_only(self):
        glossary = utr_lint.Glossary(allow=["код"], banned={"кодекс": "свод законов"})
        rules = {f.rule for f in self._codes("Проверьте кодекс.", utr_lint.Linter(glossary=glossary))}
        self.assertIn("STR041", rules)

    def test_allow_still_silences_lexical_rule(self):
        glossary = utr_lint.Glossary(allow=["кэш"], banned={"кэш": "хранилище"})
        self.assertEqual(self._codes("Проверьте кэш.", utr_lint.Linter(glossary=glossary)), [])

    def test_abbreviation_line_follows_source_lines(self):
        glossary = utr_lint.Glossary(abbreviations={"SLA": "соглашение об уровне сервиса"})
        linter = utr_lint.Linter(glossary=glossary)
        units = [(number, text, True) for number, text in
                 utr_lint.extract_comments(["# строка", "", "# ещё", "", "", "# SLA это плохо"], ".py")]
        findings = linter.check_abbreviations("a.py", units)
        self.assertEqual([f.line for f in findings], [6])

    def test_disable_file_works_after_thirty_lines(self):
        lines = ["Текст %d." % i for i in range(35)] + ["utr-lint: disable-file"]
        self.assertIsNone(utr_lint.suppressed_lines(lines))

    def test_disable_marker_in_code_block_ignored(self):
        lines = ["```markdown", "<!-- utr-lint: disable-file -->", "```", "Текст."]
        self.assertEqual(utr_lint.suppressed_lines(lines), set())

    def test_horizontal_rule_is_not_frontmatter(self):
        units = utr_lint.prepare_markdown(["---", "", "Данный текст.", "", "---", "", "Конец."])
        self.assertIn("Данный текст.", [text for _, text, _ in units])

    def test_real_frontmatter_skipped(self):
        units = utr_lint.prepare_markdown(["---", "name: skill", "version: 1", "---", "Текст."])
        self.assertEqual([text for _, text, _ in units if text], ["Текст."])


class ReportModeTest(unittest.TestCase):
    """Отчёт о работе: краткое причастие сообщает результат (8.2.3.13 про инструкции)."""

    def _codes(self, text, mode):
        linter = utr_lint.Linter(mode=mode)
        units = utr_lint.prepare_markdown(text.splitlines())
        return {f.rule for f in linter.check_document("x.md", units)}

    def test_short_participle_allowed_in_report(self):
        self.assertNotIn("STR012", self._codes("Гонка исправлена.", "report"))

    def test_short_participle_flagged_in_docs(self):
        self.assertIn("STR012", self._codes("Гонка исправлена.", "docs"))

    def test_verbose_passive_still_flagged_in_report(self):
        self.assertIn("STR012", self._codes("Гонка была исправлена.", "report"))

    def test_reflexive_passive_still_flagged_in_report(self):
        self.assertIn("STR012", self._codes("Гонка исправляется.", "report"))


class BeforeAfterTest(unittest.TestCase):
    """Сравнение исходника и результата (--before)."""

    def _codes(self, before, after):
        return {f.rule for f in utr_lint.compare_texts(before, after, "x.md")}

    def test_identical_text_has_no_comparison_findings(self):
        text = "Таймаут 30 с. Удалите только копию `-f`."
        self.assertEqual(utr_lint.compare_texts(text, text, "x.md"), [])

    def test_lost_literal_detected(self):
        self.assertIn("STR101", self._codes("Запустите `--force`.", "Запустите сборку."))

    def test_kept_literal_not_reported(self):
        self.assertNotIn("STR101", self._codes("Запустите `--force`.", "Запустите `--force` сейчас."))

    def test_number_change_detected(self):
        self.assertIn("STR102", self._codes("Таймаут 30 с.", "Таймаут 60 с."))

    def test_unit_change_detected(self):
        codes = self._codes("Таймаут 30 с.", "Таймаут 30 мин.")
        self.assertIn("STR103", codes)
        self.assertNotIn("STR102", codes)

    def test_negation_loss_detected(self):
        self.assertIn("STR110", self._codes("Не удаляйте файл.", "Удалите файл."))

    def test_bound_change_detected(self):
        self.assertIn("STR118", self._codes("Повторите не более 2 раз.",
                                           "Повторите не менее 2 раз."))

    def test_year_is_not_unit_change(self):
        self.assertNotIn("STR103", self._codes("Документ принят в 2020 г.",
                                              "Документ принят в 2020 году."))

    def test_full_unit_forms_match_short_forms(self):
        self.assertNotIn("STR103", self._codes("Длина 5 м. Кабель 10 см.",
                                              "Длина 5 метров. Кабель 10 сантиметров."))

    def test_comparative_more_is_not_bound(self):
        self.assertNotIn("STR118", self._codes("Это более удобно.", "Это удобнее."))

    def test_marker_replacement_detected(self):
        self.assertIn("STR110", self._codes("Не удаляйте файл.", "Без удаления файла."))

    def test_latin_restriction_target(self):
        messages = [f.message for f in utr_lint.compare_texts("только API", "только API-ключ", "x.md")]
        self.assertTrue(any("api-ключ" in message for message in messages))

    def test_empty_restriction_target_not_reported(self):
        self.assertNotIn("STR120", self._codes("Только копию.", "Только."))

    def test_code_span_still_detected(self):
        self.assertIn("STR101", self._codes("Ключ `API_KEY`.", "Ключ."))

    def test_quote_still_detected(self):
        self.assertIn("STR101", self._codes("Надпись «Стоп».", "Надпись."))

    def test_before_rejects_directory(self):
        with tempfile.TemporaryDirectory() as root:
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                result = utr_lint.main([root, "--before", os.path.join(root, "before.md")])
        self.assertEqual(result, 2)

    def test_before_rejects_stdin(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = utr_lint.main(["a.md", "--before", "-"])
        self.assertEqual(result, 2)

    def test_hook_and_before_conflict(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = utr_lint.main(["--hook", "--before", "before.md"])
        self.assertEqual(result, 2)

    def test_adversarial_number_chain_is_fast(self):
        start = time.monotonic()
        utr_lint.quantity_counter("1" + ",1" * 4000)
        self.assertLess(time.monotonic() - start, 2.0)

    def test_adversarial_backtick_run_is_fast(self):
        start = time.monotonic()
        utr_lint.literal_counter("`" * 4000)
        self.assertLess(time.monotonic() - start, 2.0)

    def test_restriction_scope_change_detected(self):
        self.assertIn("STR120", self._codes("После проверки удалите только временную копию.",
                                           "Только после проверки удалите временную копию."))

    def test_reordered_restriction_not_reported(self):
        self.assertNotIn("STR120", self._codes("Только после проверки удалите только копию.",
                                              "Удалите только копию только после проверки."))

    def test_marker_inside_code_ignored(self):
        codes = self._codes("Сравните `не более`.", "Сравните.")
        self.assertIn("STR101", codes)
        self.assertNotIn("STR110", codes)
        self.assertNotIn("STR118", codes)

    def test_cli_before_compares(self):
        with tempfile.TemporaryDirectory() as root:
            before = os.path.join(root, "before.md")
            after = os.path.join(root, "after.md")
            with open(before, "w", encoding="utf-8") as handle:
                handle.write("Запустите `--force`.\n")
            with open(after, "w", encoding="utf-8") as handle:
                handle.write("Запустите сборку.\n")
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = utr_lint.main([after, "--before", before, "--fail-on", "never"])
        self.assertEqual(result, 0)
        self.assertIn("STR101", stdout.getvalue())

    def test_cli_before_requires_one_file(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = utr_lint.main(["a.md", "b.md", "--before", "before.md"])
        self.assertEqual(result, 2)
        self.assertIn("--before", stderr.getvalue())

    def test_json_line_is_null_for_document_findings(self):
        finding = utr_lint.compare_texts("`x`", "", "x.md")[0]
        self.assertIsNone(finding.as_dict()["line"])


if __name__ == "__main__":
    unittest.main()
