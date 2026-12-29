from eigenaugen.src import markdown

TEXT = """\
intro
## One
a
```md
## not a heading
```
## Two

  ~~~~
  ## code
  ~~~
  ~~~~
b
### Sub
"""


def test_sections_skip_code_blocks():
    assert markdown.sections(TEXT, "## ") == [
        ("One", "a\n```md\n## not a heading\n```"),
        ("Two", "~~~~\n  ## code\n  ~~~\n  ~~~~\nb\n### Sub"),
    ]
    assert markdown.sections(TEXT, "### ") == [("Sub", "")]


def test_inline_code_opens_no_block():
    marked = list(markdown.mark_code(["```x```", "text", "```", "code"]))
    assert [is_code for _, is_code in marked] == [False, False, True, True]
