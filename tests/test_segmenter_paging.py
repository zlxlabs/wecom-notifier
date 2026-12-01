import json
import subprocess
import sys

import pytest

from wecom_notifier.core.segmenter import MessageSegmenter


def markdown_link(byte_count):
    prefix, suffix = "[link](https://example.com/", ")"
    return prefix + "a" * (byte_count - len(prefix + suffix)) + suffix


def segment_markdown_with_deadline(content, budget):
    # A wedged segmenter must not hang the suite. Return the real SegmentInfo
    # fields from the child so the parent can check the outbound content bytes.
    child = subprocess.run(
        [sys.executable, "-c", """
import json
import sys
from dataclasses import asdict
from wecom_notifier.core.segmenter import MessageSegmenter

content = sys.stdin.buffer.read().decode('utf-8')
segments = MessageSegmenter(int(sys.argv[1])).segment(content, 'markdown')
print(json.dumps([asdict(segment) for segment in segments]))
""", str(budget)],
        input=content.encode("utf-8"),
        capture_output=True,
        check=True,
        timeout=5,
    )
    return json.loads(child.stdout)


def assert_numbered_pages(pages, budget, original):
    assert len(pages) > 1
    bodies = []
    for index, page in enumerate(pages, 1):
        marker = f"(Page {index}/{len(pages)})\n"
        assert page["page_number"] == index
        assert page["total_pages"] == len(pages)
        assert page["content"].startswith(marker)
        assert len(page["content"].encode("utf-8")) <= budget
        bodies.append(page["content"][len(marker):])
    assert "".join(bodies) == original


def test_markdown_3789_byte_links_do_not_oscillate():
    link = markdown_link(3789)
    assert len(link.encode("utf-8")) == 3789
    original = "\n".join([link] * 8)
    pages = segment_markdown_with_deadline(original, 3800)
    assert len(pages) == 9
    assert_numbered_pages(pages, 3800, original)


@pytest.mark.parametrize("last_short_total", [9, 99])
def test_markdown_terminates_across_page_number_digit_boundary(last_short_total):
    budget = 512
    short_payload = budget - len(f"(Page {last_short_total}/{last_short_total})\n")
    link = markdown_link(short_payload)
    # At the short prefix width the newline needs its own page: 9→10 / 99→100.
    # At the longer width the oversized links split as text. The shorter last
    # link offsets the two extra prefix bytes per page plus the single newline.
    last_link = markdown_link(short_payload - 2 * last_short_total - 1)
    original = link + "\n" + link * (last_short_total - 2) + last_link
    pages = segment_markdown_with_deadline(original, budget)
    assert len(pages) == last_short_total
    assert_numbered_pages(pages, budget, original)


def test_reviewed_code_pages_keep_standalone_fences():
    code = "0123456789" * 6
    segmenter = MessageSegmenter(64)
    # Use real pages from before review; the closing fence has no trailing LF.
    reviewed = segmenter.segment(f"```python\n{code}\n```", "markdown")
    assert len(reviewed) == 2
    assert all(page.content.endswith("\n```") for page in reviewed)

    # Both blocks would fit in a single page if their boundary were discarded.
    pages = segmenter._segment_reviewed(reviewed, "markdown", budget=200)
    blocks = [page.content.split("\n") for page in pages]
    assert len(blocks) == 2
    bodies = []
    for index, (page, lines) in enumerate(zip(pages, blocks), 1):
        marker, opening, *body, closing = lines
        assert (marker, opening, closing) == (f"(Page {index}/2)", "```python", "```")
        assert len(page.content.encode("utf-8")) <= 200
        bodies.append("\n".join(body))
    # The last body still includes the original LF before the closing fence.
    assert "".join(bodies) == code + "\n"
