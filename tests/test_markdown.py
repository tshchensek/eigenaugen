import pytest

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


@pytest.mark.parametrize("opener", ["1. ```sh", "  * ```", "* Fix: ```py", "- 1) ~~~"])
def test_a_list_item_may_begin_with_a_code_block(opener):
    closer = "  ~~~" if "~" in opener else "  ```"
    lines = [opener, "## code", closer, "## Next"]
    # The opening line is the item's own line, so it is no code.
    assert [is_code for _, is_code in markdown.mark_code(lines)] == [
        False,
        True,
        True,
        False,
    ]


def test_inline_code_opens_no_block():
    marked = list(markdown.mark_code(["```x```", "* ```x``` y", "```", "code"]))
    assert [is_code for _, is_code in marked] == [False, False, True, True]
