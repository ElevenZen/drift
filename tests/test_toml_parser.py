import textwrap
import unittest

from drift.utils.toml_utils import (
    parse_toml,
    _parse_toml_fallback,
    parse_toml_value,
    split_array_elements,
    dump_toml,
)


class TestParseTomlValue(unittest.TestCase):
    """Targeted tests for parse_toml_value and its scalar/array tokenizer helpers."""

    def test_parse_toml_value_strings(self) -> None:
        self.assertEqual(parse_toml_value('"hello"'), "hello")
        self.assertEqual(parse_toml_value("'world'"), "world")
        self.assertEqual(parse_toml_value('"escaped \\" quote"'), 'escaped " quote')
        self.assertEqual(parse_toml_value('"new\\nline"'), "new\nline")

    def test_parse_toml_value_multiline_basic(self) -> None:
        # Multiline basic string with leading newline trimmed
        self.assertEqual(parse_toml_value('"""\nline 1\nline 2\n"""'), "line 1\nline 2\n")
        # Single-line triple quotes
        self.assertEqual(parse_toml_value('"""single line"""'), "single line")
        # Line continuation: backslash trims newline and following whitespace
        self.assertEqual(
            parse_toml_value('"""The quick brown \\\n  fox jumps over \\\n  the lazy dog."""'),
            "The quick brown fox jumps over the lazy dog."
        )
        # Quotes inside multiline string
        self.assertEqual(
            parse_toml_value('"""Contains "quotes" and \\"escaped\\" inside"""'),
            'Contains "quotes" and "escaped" inside'
        )
        # Empty multiline
        self.assertEqual(parse_toml_value('""""""'), "")

    def test_parse_toml_value_multiline_literal(self) -> None:
        # Multiline literal string (no escape processing, verbatim content)
        self.assertEqual(
            parse_toml_value("'''\nline 1 \\not_escaped\nline 2\n'''"),
            "line 1 \\not_escaped\nline 2\n"
        )
        self.assertEqual(parse_toml_value("'''single line'''"), "single line")
        self.assertEqual(parse_toml_value("''''''"), "")

    def test_parse_toml_value_booleans(self) -> None:
        self.assertEqual(parse_toml_value('true'), True)
        self.assertEqual(parse_toml_value('FALSE'), False)

    def test_parse_toml_value_numbers(self) -> None:
        self.assertEqual(parse_toml_value('42'), 42)
        self.assertEqual(parse_toml_value('-12'), -12)
        self.assertEqual(parse_toml_value('3.14'), 3.14)
        self.assertEqual(parse_toml_value('-0.5'), -0.5)

    def test_parse_toml_value_fallback_unquoted(self) -> None:
        self.assertEqual(parse_toml_value('unquoted_str'), 'unquoted_str')
        self.assertEqual(parse_toml_value(''), "")

    def test_split_array_elements_basic(self) -> None:
        self.assertEqual(split_array_elements('"a", "b", "c"'), ['"a"', '"b"', '"c"'])
        self.assertEqual(split_array_elements('"a, b", "c"'), ['"a, b"', '"c"'])
        self.assertEqual(split_array_elements("'a', 'b'"), ["'a'", "'b'"])

    def test_split_array_elements_nested_structures(self) -> None:
        # Nested brackets
        self.assertEqual(
            split_array_elements('[1, 2], [3, 4]'),
            ['[1, 2]', '[3, 4]']
        )
        # Nested braces (inline tables)
        self.assertEqual(
            split_array_elements('{ a = 1, b = 2 }, { c = 3 }'),
            ['{ a = 1, b = 2 }', '{ c = 3 }']
        )
        # Mixed nested brackets and braces
        self.assertEqual(
            split_array_elements('[{ name = "git", optional = true }], "base"'),
            ['[{ name = "git", optional = true }]', '"base"']
        )

    def test_split_array_elements_trailing_comma(self) -> None:
        self.assertEqual(split_array_elements('1, 2, 3,'), ['1', '2', '3'])
        self.assertEqual(split_array_elements('"a", "b",'), ['"a"', '"b"'])
        # Empty string literal element should be preserved, trailing whitespace ignored
        self.assertEqual(split_array_elements('"", "non-empty", '), ['""', '"non-empty"'])

    def test_split_array_elements_unclosed_or_unmatched_raises(self) -> None:
        # Unclosed brackets, braces, or quotes
        with self.assertRaises(ValueError):
            split_array_elements('1, 2, [3, 4')
        with self.assertRaises(ValueError):
            split_array_elements('{ a = 1')
        with self.assertRaises(ValueError):
            split_array_elements('"unclosed')
        with self.assertRaises(ValueError):
            split_array_elements("'unclosed")
        # Unmatched closing delimiters
        with self.assertRaises(ValueError):
            split_array_elements('1, 2], 3')
        with self.assertRaises(ValueError):
            split_array_elements('1, 2}, 3')

    def test_parse_toml_array_value_primitives(self) -> None:
        # String arrays
        self.assertEqual(parse_toml_value('["a", "b"]'), ["a", "b"])
        self.assertEqual(parse_toml_value('[]'), [])
        self.assertEqual(parse_toml_value('[   ]'), [])
        # Integer and float arrays
        self.assertEqual(parse_toml_value('[1, 2, 3]'), [1, 2, 3])
        self.assertEqual(parse_toml_value('[1.5, -2.5, 3.0]'), [1.5, -2.5, 3.0])
        # Boolean arrays
        self.assertEqual(parse_toml_value('[true, false, true]'), [True, False, True])
        # Mixed primitives
        self.assertEqual(parse_toml_value('[1, "hello", true, 3.14]'), [1, "hello", True, 3.14])

    def test_parse_toml_array_value_commas_and_escapes(self) -> None:
        # Commas within quotes should not be treated as delimiters
        self.assertEqual(parse_toml_value('["a, b", "c, d, e"]'), ["a, b", "c, d, e"])
        self.assertEqual(parse_toml_value("['single, comma', 'second']"), ["single, comma", "second"])
        # Escapes
        self.assertEqual(parse_toml_value('["line1\\nline2", "tab\\tval"]'), ["line1\nline2", "tab\tval"])

    def test_parse_toml_array_value_nested_arrays(self) -> None:
        # 2D arrays
        self.assertEqual(parse_toml_value('[[1, 2], [3, 4]]'), [[1, 2], [3, 4]])
        self.assertEqual(parse_toml_value('[[], ["a", "b"]]'), [[], ["a", "b"]])
        # 3D arrays
        self.assertEqual(parse_toml_value('[[[1]], [[2]]]'), [[[1]], [[2]]])

    def test_parse_toml_array_value_inline_tables(self) -> None:
        # Inline table alone
        self.assertEqual(parse_toml_value('{ name = "git", optional = true }'), {"name": "git", "optional": True})
        self.assertEqual(parse_toml_value('{}'), {})
        # Array of inline tables
        self.assertEqual(
            parse_toml_value('[{ name = "git", optional = true }, { name = "base", optional = false }]'),
            [{"name": "git", "optional": True}, {"name": "base", "optional": False}]
        )
        # Array with mixed strings and inline tables
        self.assertEqual(
            parse_toml_value('["base", { name = "git", optional = true }]'),
            ["base", {"name": "git", "optional": True}]
        )

    def test_parse_toml_nested_inline_tables(self) -> None:
        # Nested inline tables are supported by TOML spec and parsed recursively
        self.assertEqual(
            parse_toml_value('{ outer = { inner = "val", count = 42 }, active = true }'),
            {"outer": {"inner": "val", "count": 42}, "active": True}
        )
        self.assertEqual(
            parse_toml_value('{ a = { b = { c = "deep" } } }'),
            {"a": {"b": {"c": "deep"}}}
        )
        # Array containing nested inline tables
        self.assertEqual(
            parse_toml_value('[{ dep = { name = "nvim", config = { lazy = true } } }]'),
            [{"dep": {"name": "nvim", "config": {"lazy": True}}}]
        )

    def test_parse_toml_array_the_void(self) -> None:
        # Deeply nested empty arrays (from toml-test empty.toml)
        self.assertEqual(parse_toml_value("[[[[[]]]]]"), [[[[[]]]]])
        self.assertEqual(parse_toml_value("[[], []]"), [[], []])

    def test_parse_toml_array_nospaces(self) -> None:
        # Compact arrays with no spaces (from toml-test array-nospaces.toml)
        self.assertEqual(parse_toml_value("[1,2,3]"), [1, 2, 3])
        self.assertEqual(parse_toml_value("[[1,2],[3,4]]"), [[1, 2], [3, 4]])

    def test_parse_toml_array_heterogeneous(self) -> None:
        # Arrays with mixed scalar types (from toml-test heterogeneous.toml)
        self.assertEqual(parse_toml_value('[1, "two", 3.14, true, false]'), [1, "two", 3.14, True, False])


class TestFallbackTomlParser(unittest.TestCase):
    """Dedicated tests for _parse_toml_fallback and standard TOML parsing."""

    def setUp(self) -> None:
        self.parsers = [parse_toml, _parse_toml_fallback]

    def test_quoted_assignment_keys_are_unquoted(self) -> None:
        """Quoted keys (including keys containing '=') must be unquoted by every parser."""
        toml_str = (
            '[packages.enable]\n'
            '"my.pkg" = true\n'
            '\'lit.key\' = false\n'
            '"q\\"k" = true\n'
            '"a=b" = false\n'
            'bare = true\n'
            'inline = { "x=y" = 1, \'c.d\' = 2 }\n'
        )
        for parser in self.parsers:
            with self.subTest(parser=parser.__name__):
                parsed = parser(toml_str)
                self.assertEqual(
                    parsed["packages"]["enable"],
                    {
                        "my.pkg": True,
                        "lit.key": False,
                        'q"k': True,
                        "a=b": False,
                        "bare": True,
                        "inline": {"x=y": 1, "c.d": 2},
                    },
                )

    def test_parse_toml_basic(self) -> None:
        toml_str = """
        # Global Comment
        key = "value"  # Inline comment
        number = 42
        enabled = true
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertEqual(data.get("key"), "value")
            self.assertEqual(data.get("number"), 42)
            self.assertEqual(data.get("enabled"), True)

    def test_parse_toml_with_tables(self) -> None:
        toml_str = """
        [workspace]
        render_directory = "my_render"
        install_directory = "my_install"

        [packages.enable]
        shell = true
        nvim = false
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertIn("workspace", data)
            self.assertEqual(data["workspace"]["render_directory"], "my_render")
            self.assertEqual(data["workspace"]["install_directory"], "my_install")
            self.assertIn("packages", data)
            self.assertEqual(data["packages"]["enable"]["shell"], True)
            self.assertEqual(data["packages"]["enable"]["nvim"], False)

    def test_parse_toml_multiline_array(self) -> None:
        toml_str = """
        [package]
        name = "test_pkg"
        fully_controlled_dirs = [
            "dir1", # Comment inside
            "dir2"  # Another comment
        ]
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertIn("package", data)
            self.assertEqual(data["package"]["name"], "test_pkg")
            self.assertEqual(data["package"]["fully_controlled_dirs"], ["dir1", "dir2"])

    def test_parse_toml_multiline_array_with_trailing_comma(self) -> None:
        toml_str = """
        [package]
        items = [
            "item1",
            "item2",
        ]
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertEqual(data["package"]["items"], ["item1", "item2"])

    def test_parse_toml_multiline_nested_arrays(self) -> None:
        toml_str = """
        [matrix]
        grid = [
            [1, 2],
            [3, 4],
        ]
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertEqual(data["matrix"]["grid"], [[1, 2], [3, 4]])

    def test_parse_toml_dotted_tables(self) -> None:
        toml_str = """
        [table.subtable]
        val = "nested"
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertIn("table", data)
            self.assertIn("subtable", data["table"])
            self.assertEqual(data["table"]["subtable"]["val"], "nested")

    def test_parse_toml_array_of_tables(self) -> None:
        toml_str = """
        [package]
        name = "neovim"

        [[package.dependencies]]
        name = "base"
        optional = false

        [[package.dependencies]]
        name = "git"
        optional = true
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertIn("package", data)
            self.assertEqual(data["package"]["name"], "neovim")
            deps = data["package"]["dependencies"]
            self.assertEqual(len(deps), 2)
            self.assertEqual(deps[0], {"name": "base", "optional": False})
            self.assertEqual(deps[1], {"name": "git", "optional": True})

    def test_parse_toml_fallback_lenient_mixed_array_extension(self) -> None:
        # Standard library tomllib (Python 3.11+) raises TOMLDecodeError if an inline array
        # is extended via [[...]]. _parse_toml_fallback is lenient and allows appending
        # array-of-tables dictionaries to an existing list.
        toml_str = """
        [package]
        dependencies = ["base"]

        [[package.dependencies]]
        name = "git"
        optional = true
        """
        data = _parse_toml_fallback(toml_str)
        self.assertEqual(
            data["package"]["dependencies"],
            [
                "base",
                {"name": "git", "optional": True},
            ],
        )

    def test_parse_toml_array_subtables(self) -> None:
        # Array of tables with subtables (from toml-test array-subtables.toml)
        toml_str = """
        [[arr]]
        [arr.subtab]
        val = 1

        [[arr]]
        [arr.subtab]
        val = 2
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertIn("arr", data)
            self.assertEqual(len(data["arr"]), 2)
            self.assertEqual(data["arr"][0]["subtab"]["val"], 1)
            self.assertEqual(data["arr"][1]["subtab"]["val"], 2)

    def test_parse_toml_array_the_void_doc(self) -> None:
        # Deeply nested empty array in document
        toml_str = 'thevoid = [[[[[]]]]]'
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertEqual(data["thevoid"], [[[[[]]]]])

    def test_parse_toml_array_nospaces_doc(self) -> None:
        # Document with compact arrays without spaces
        toml_str = """
        ints=[1,2,3]
        nested=[[1,2],[3,4]]
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertEqual(data["ints"], [1, 2, 3])
            self.assertEqual(data["nested"], [[1, 2], [3, 4]])

    def test_parse_toml_array_heterogeneous_doc(self) -> None:
        # Document with heterogeneous arrays
        toml_str = """
        mixed = [1, "two", 3.14, true, false]
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertEqual(data["mixed"], [1, "two", 3.14, True, False])

    def test_parse_toml_array_escaped_quotes_and_comments(self) -> None:
        # Array with escaped quotes, backslashes, and hash marks inside string literals
        toml_str = r"""
        items = [
            "item with \" # hash",
            "item with \\ backslash",
            "normal item" # trailing comment
        ]
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertEqual(data["items"], ['item with " # hash', 'item with \\ backslash', 'normal item'])

    def test_parse_toml_array_interspersed_comments_and_blank_lines(self) -> None:
        # Array with comments on separate lines, trailing comma, and empty lines
        toml_str = """
        [package]
        dependencies = [
            # Base requirements
            "core-utils",

            # Terminal tools
            "zsh", # shell
            "tmux",

            # Editor
            { name = "neovim", optional = true },
        ]
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertEqual(
                data["package"]["dependencies"],
                [
                    "core-utils",
                    "zsh",
                    "tmux",
                    {"name": "neovim", "optional": True},
                ]
            )

    def test_parse_toml_array_of_inline_tables_with_arrays(self) -> None:
        # Array containing inline tables that themselves contain nested arrays
        toml_str = """
        rules = [
            { id = 1, tags = ["fast", "safe"] },
            { id = 2, tags = [] },
            { id = 3, tags = ["slow"] },
        ]
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertEqual(
                data["rules"],
                [
                    {"id": 1, "tags": ["fast", "safe"]},
                    {"id": 2, "tags": []},
                    {"id": 3, "tags": ["slow"]},
                ]
            )

    def test_parse_toml_nested_mixed_arrays(self) -> None:
        # 2D nested arrays with mixed types
        toml_str = """
        matrix = [
            [1, 2, 3],
            ["a", "b", "c"],
            [true, false],
        ]
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertEqual(
                data["matrix"],
                [
                    [1, 2, 3],
                    ["a", "b", "c"],
                    [True, False],
                ]
            )

    def test_parse_toml_nested_inline_tables_doc(self) -> None:
        toml_str = """
        [package]
        name = "editor"
        metadata = { author = { name = "Alice", team = "Dev" }, version = 1 }
        """
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertEqual(data["package"]["name"], "editor")
            self.assertEqual(
                data["package"]["metadata"],
                {"author": {"name": "Alice", "team": "Dev"}, "version": 1}
            )

    def test_parse_toml_multiline_basic_doc(self) -> None:
        toml_str = textwrap.dedent('''
        [env.override]
        SCRIPT = """
        #!/usr/bin/env bash
        # Internal comment preserved
        echo "hello"
        """ # Closing comment stripped
        NUMBER = 42
        ''')
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertEqual(data["env"]["override"]["NUMBER"], 42)
            self.assertEqual(
                data["env"]["override"]["SCRIPT"],
                '#!/usr/bin/env bash\n# Internal comment preserved\necho "hello"\n'
            )

    def test_parse_toml_multiline_literal_doc(self) -> None:
        toml_str = textwrap.dedent("""
        [env.override]
        REGEX = '''
        ^[a-z]+\\s+\\d+$
        '''
        PATH = '''C:\\Users\\default\\bin'''
        """)
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertEqual(
                data["env"]["override"]["REGEX"],
                "^[a-z]+\\s+\\d+$\n"
            )
            self.assertEqual(
                data["env"]["override"]["PATH"],
                "C:\\Users\\default\\bin"
            )

    def test_parse_toml_multiline_in_array(self) -> None:
        toml_str = textwrap.dedent('''
        [scripts]
        commands = [
            """
echo 1
""",
            """
echo 2
""",
            \'\'\'
literal \\value
\'\'\',
        ]
        ''')
        for parser in self.parsers:
            data = parser(toml_str)
            self.assertEqual(
                data["scripts"]["commands"],
                [
                    "echo 1\n",
                    "echo 2\n",
                    "literal \\value\n",
                ]
            )

    def test_parse_toml_unclosed_quotes_or_brackets(self) -> None:
        bad_toml = 'key = "unclosed string'
        with self.assertRaises(ValueError):
            _parse_toml_fallback(bad_toml)

        bad_array = 'key = [1, 2, 3'
        with self.assertRaises(ValueError):
            _parse_toml_fallback(bad_array)

    def test_single_pass_escape_decoding_preserves_windows_paths_and_rejects_bad_escapes(self) -> None:
        """Verifies _parse_toml_fallback preserves escaped backslashes before r/t/n/b/f/quotes and matches TOML v1.0."""
        win_path = (
            r"C:\Users\runneradmin\AppData\Local\Temp\tmp12345\bin\new\files\quote_end\\"
            r";D:\tools\runtime"
        )
        data = {
            "env": {
                "override": {
                    "PATH": win_path,
                    "MIXED": "a\\nb\nc\\td\te\\rf\rg\\bh\bi\\fj\fk\\\"l\"m\\\\n",
                    "UNICODE": "A=\u0041;S=\U0001F600",
                }
            }
        }
        dumped = dump_toml(data)
        for parser in self.parsers:
            with self.subTest(parser=parser.__name__):
                self.assertEqual(parser(dumped), data)

        # Direct double-quoted Windows path + Unicode escapes + single-quoted literal verbatim backslashes
        raw_toml = (
            'win_basic = "C:\\\\Users\\\\runneradmin\\\\AppData\\\\Local\\\\Temp\\\\tmp123\\\\bin\\\\new\\\\file"\n'
            'unicode_basic = "\\u0041\\U0001F600"\n'
            "win_literal = 'C:\\Users\\runneradmin\\tmp\\new'\n"
            "doubled_literal = 'a\\\\b'\n"
            'ml_escaped_bs = """foo\\\\\nbar"""\n'
            'ml_triple_bs = """foo\\\\\\\n   bar"""\n'
            'ml_line_cont = """foo\\   \n\n  bar"""\n'
        )
        for parser in self.parsers:
            with self.subTest(raw_parser=parser.__name__):
                parsed = parser(raw_toml)
                self.assertEqual(
                    parsed["win_basic"],
                    r"C:\Users\runneradmin\AppData\Local\Temp\tmp123\bin\new\file",
                )
                self.assertEqual(parsed["unicode_basic"], "A\U0001F600")
                self.assertEqual(parsed["win_literal"], r"C:\Users\runneradmin\tmp\new")
                self.assertEqual(parsed["doubled_literal"], r"a\\b")
                self.assertEqual(parsed["ml_escaped_bs"], "foo\\\nbar")
                self.assertEqual(parsed["ml_triple_bs"], "foo\\bar")
                self.assertEqual(parsed["ml_line_cont"], "foobar")

        # Invalid escapes & invalid Unicode surrogates raise ValueError across both parsers
        for bad_toml in (
            'bad = "C:\\Users\\test"\n',
            'bad = "\\q"\n',
            'bad = "\\uD800"\n',
            'bad = "\\U00110000"\n',
        ):
            for parser in self.parsers:
                with self.subTest(bad_toml=bad_toml, parser=parser.__name__):
                    with self.assertRaises(ValueError):
                        parser(bad_toml)


class TestDumpToml(unittest.TestCase):
    """Unit tests for dump_toml serialization, multiline escaping, and roundtrip parsing."""

    def test_dump_toml_multiline_string_escaping(self) -> None:
        data = {
            "package": {
                "name": "my_pkg",
                "description": "Line 1\nLine 2\nLine 3",
                "notes": "Tab:\t, Windows Line:\r\n, Backslash: \\, Quotes: \"Hello\"",
            },
            "env": {
                "override": {
                    "SCRIPT": "echo 'hello'\necho 'world'\n",
                }
            }
        }

        toml_str = dump_toml(data)
        # Ensure raw literal line breaks are NOT in the serialized string literals
        for line in toml_str.splitlines():
            if line.startswith("description ="):
                self.assertIn(r"\n", line)
                self.assertNotIn("\n", line[len("description ="):])

        parsed = parse_toml(toml_str)
        self.assertEqual(parsed["package"]["name"], "my_pkg")
        self.assertEqual(parsed["package"]["description"], "Line 1\nLine 2\nLine 3")
        self.assertEqual(parsed["package"]["notes"], "Tab:\t, Windows Line:\r\n, Backslash: \\, Quotes: \"Hello\"")
        self.assertEqual(parsed["env"]["override"]["SCRIPT"], "echo 'hello'\necho 'world'\n")

    def test_dump_toml_roundtrip_data_types(self) -> None:
        data = {
            "version": 1,
            "debug": True,
            "ratio": 3.14,
            "tags": ["a\nb", "c", "d"],
            "empty": None,
            "package": {
                "enable_render": False,
                "count": 42,
            }
        }

        toml_str = dump_toml(data)
        parsed = parse_toml(toml_str)
        self.assertEqual(parsed["version"], 1)
        self.assertEqual(parsed["debug"], True)
        self.assertEqual(parsed["ratio"], 3.14)
        self.assertEqual(parsed["tags"], ["a\nb", "c", "d"])
        self.assertNotIn("empty", parsed)
        self.assertEqual(parsed["package"]["enable_render"], False)
        self.assertEqual(parsed["package"]["count"], 42)

    def test_dump_toml_array_types(self) -> None:
        data = {
            "config": {
                "empty_list": [],
                "string_list": ["apple", "banana", "cherry"],
                "int_list": [10, 20, 30],
                "bool_list": [True, False, True],
            }
        }
        toml_str = dump_toml(data)
        parsed = parse_toml(toml_str)
        self.assertEqual(parsed["config"]["empty_list"], [])
        self.assertEqual(parsed["config"]["string_list"], ["apple", "banana", "cherry"])
        self.assertEqual(parsed["config"]["int_list"], [10, 20, 30])
        self.assertEqual(parsed["config"]["bool_list"], [True, False, True])

    def test_dump_toml_deep_nested_subtables_and_arrays_of_tables(self) -> None:
        data = {
            "package": {"name": "pkg_deep"},
            "render": {
                "engine": [
                    {"name": "envst", "suffix": "envst", "render_command": ["internal"]},
                    {"name": "j2", "suffix": "j2", "render_command": ["j2", "%s"]},
                ]
            },
            "hooks": {
                "timeout": 45,
                "post_install": {
                    "command": "drift_hooks/post.sh",
                    "failure_is_fatal": False,
                },
                "custom": {
                    "build": {
                        "tier": "source",
                        "timeout": 120,
                        "command": ["drift_hooks/step1.sh", "drift_hooks/step2.sh"],
                    }
                },
                "windows": {
                    "custom": {
                        "build": {
                            "command": "drift_hooks/build.ps1",
                        }
                    }
                },
            },
            "quoted": {
                "a.b": {"k v": "ok"},
            },
        }
        toml_str = dump_toml(data)
        self.assertIn("[[render.engine]]", toml_str)
        self.assertIn("[hooks.custom.build]", toml_str)
        self.assertIn("[hooks.windows.custom.build]", toml_str)
        parsed = parse_toml(toml_str)
        self.assertEqual(parsed, data)
        # Also verify the Python < 3.11 fallback parser handles quoted dotted headers & nested subtables
        from drift.utils.toml_utils import _parse_toml_fallback
        self.assertEqual(_parse_toml_fallback(toml_str), data)

        # Verify tuple sequences in Python hooks serialize identically to TOML arrays
        tuple_data = {"hooks": {"post_install": ("drift_hooks/a.sh", "drift_hooks/b.sh")}}
        self.assertEqual(
            parse_toml(dump_toml(tuple_data)),
            {"hooks": {"post_install": ["drift_hooks/a.sh", "drift_hooks/b.sh"]}},
        )


class TestTomlParseErrorDiagnostics(unittest.TestCase):
    """Unit and integration tests for actionable TOML parse error formatting and ConfigError wrapping."""

    def test_format_toml_parse_error_adds_windows_backslash_hint(self) -> None:
        from pathlib import Path
        from drift.utils.toml_utils import format_toml_parse_error

        tmpl_path = Path("/ws/src/pkg/drift_package.envst.toml").resolve()
        static_path = Path("/ws/src/pkg/drift_package.toml").resolve()

        # 1. Rendered template + backslash/hex escape errors -> template-specific hint
        for raw_err_msg in (
            "Invalid hex value (at line 2, column 25)",
            "Unescaped '\\' in a string (at line 2, column 25)",
            "Illegal character '\\' (at line 2, column 25)",
            "Escaped character is not a Unicode scalar value (at line 2, column 25)",
        ):
            with self.subTest(raw_err_msg=raw_err_msg):
                msg = format_toml_parse_error(
                    ValueError(raw_err_msg),
                    source_path=tmpl_path,
                    is_rendered_template=True,
                )
                self.assertIn(f"Failed to parse rendered TOML from template '{tmpl_path.as_posix()}'", msg)
                self.assertIn("Hint:", msg)
                self.assertIn("single-quoted TOML literal strings", msg)
                self.assertIn("static '.toml' file", msg)

        # 2. Static TOML + backslash/hex escape error -> static TOML hint (without template advice)
        static_msg = format_toml_parse_error(
            ValueError("Invalid hex value (at line 2, column 25)"),
            source_path=static_path,
            is_rendered_template=False,
        )
        self.assertIn(f"Failed to parse TOML in '{static_path.as_posix()}'", static_msg)
        self.assertIn("Hint:", static_msg)
        self.assertIn("double backslashes", static_msg)
        self.assertNotIn("static '.toml' file", static_msg)

        # 3. Unrelated syntax error -> concise error without backslash hint
        plain_msg = format_toml_parse_error(
            ValueError("Toml format error, unclosed brackets or quotes."),
            source_path=tmpl_path,
            is_rendered_template=True,
        )
        self.assertIn(f"Failed to parse rendered TOML from template '{tmpl_path.as_posix()}'", plain_msg)
        self.assertNotIn("Hint:", plain_msg)

        # 4. No source_path -> generic header
        generic_msg = format_toml_parse_error(ValueError("bad toml"))
        self.assertEqual(generic_msg, "Failed to parse TOML: bad toml")

    def test_parse_config_toml_and_loaders_raise_config_error_with_template_hint(self) -> None:
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from drift.config.package_config import PackageConfig
        from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry
        from drift.config.workspace_config import WorkspaceConfig
        from drift.config.workspace_loader import parse_workspace_config_content
        from drift.core.constants import INTERNAL_RENDER_COMMAND
        from drift.core.exceptions import ConfigError
        from drift.utils.config_utils import parse_config_toml

        # 1. Direct parse_config_toml wraps syntax errors in ConfigError
        sample_path = Path("/ws/src/pkg/drift_package.envst.toml").resolve()
        with self.assertRaises(ConfigError) as cm_direct:
            parse_config_toml('key = "unclosed', source_path=sample_path, is_rendered_template=True)
        self.assertIn(sample_path.as_posix(), str(cm_direct.exception))

        # 2. Workspace template parser emits template escape hint on tomllib Invalid hex value
        ws_tmpl_path = Path("/ws/config/drift_workspace.envst.toml").resolve()
        with patch.dict(os.environ, {"WIN_HOME": r"C:\Users\test_user"}):
            with patch(
                "drift.utils.config_utils.parse_toml",
                side_effect=ValueError("Invalid hex value (at line 2, column 25)"),
            ):
                with self.assertRaises(ConfigError) as cm_ws:
                    parse_workspace_config_content(
                        '[workspace]\ndefault_target_directory = "${WIN_HOME}/out"\n',
                        ws_tmpl_path,
                    )
        self.assertIn(f"rendered TOML from template '{ws_tmpl_path.as_posix()}'", str(cm_ws.exception))
        self.assertIn("Hint:", str(cm_ws.exception))
        self.assertIn("single-quoted TOML literal strings", str(cm_ws.exception))

        # 3. Package DAG compilation wraps rendered template TOML decode errors into ConfigError naming the template
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            pkg_dir = root / "src" / "pkg_bad_toml"
            pkg_dir.mkdir(parents=True, exist_ok=True)
            tmpl_file = pkg_dir / "drift_package.envst.toml"
            tmpl_file.write_text(
                '[package]\ntarget_directory = "${WIN_HOME}/out"\n',
                encoding="utf-8",
            )
            ws = WorkspaceConfig(
                drift_root=root,
                render_engine_configs=RenderEngineRegistry(
                    [RenderEngineConfig(name="envst", suffix="envst", render_command=(INTERNAL_RENDER_COMMAND,))]
                ),
            )
            with patch.dict(os.environ, {"WIN_HOME": r"C:\Users\test_user"}):
                with patch(
                    "drift.utils.config_utils.parse_toml",
                    side_effect=ValueError("Invalid hex value (at line 2, column 25)"),
                ):
                    with self.assertRaises(ConfigError) as cm_pkg:
                        PackageConfig.compile_from_source_dir(pkg_dir, ws)
            self.assertIn(f"rendered TOML from template '{tmpl_file.as_posix()}'", str(cm_pkg.exception))
            self.assertIn("Hint:", str(cm_pkg.exception))
            self.assertIn("static '.toml' file", str(cm_pkg.exception))


if __name__ == "__main__":
    unittest.main()
