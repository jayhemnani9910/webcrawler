import pytest

from src import utils


def test_diff_keeps_lines_that_start_with_plus_or_minus():
    added, removed = utils.compute_diff('a\n-- old note --\nb', 'a\n++ New offer ++\nb')
    assert added == '++ New offer ++'
    assert removed == '-- old note --'


def test_diff_of_identical_text_is_empty():
    assert utils.compute_diff('x\ny', 'x\ny') == ('', '')


def test_normalize_url_folds_www_and_drops_tracking():
    url = utils.normalize_url('https://www.example.com/a/?utm_source=x&id=3#frag', 'example.com')
    assert url == 'https://example.com/a?id=3'


def test_is_same_site_needs_a_dot_boundary():
    assert utils.is_same_site('blog.example.com', 'example.com')
    assert not utils.is_same_site('notexample.com', 'example.com')


def test_page_text_has_one_line_per_block():
    html = """<html><head><title>T</title><style>x{}</style></head><body><nav>Home</nav><!-- note -->
      <p>Open <b>every</b>
         day<br>Closed 1.<i>5</i> h</p><table><tr><th>Item</th><th>Price</th></tr><tr><td>Bread</td><td>$4</td></tr></table>
      <ul><li>one<li>two</ul><pre>a
  b</pre><script>var x</script><noscript>Turn on JavaScript</noscript></body></html>"""
    assert utils.extract_page_text(html).splitlines() == [
        'Open every day', 'Closed 1.5 h', 'Item Price', 'Bread $4', 'one', 'two', 'a', 'b']


def test_page_text_of_an_empty_shell_is_empty():
    assert utils.extract_page_text('<html><body><div id="root"></div><script>x</script></body></html>') == ''


def test_selector_keeps_only_the_matched_parts():
    html = '<div class="box">Price <b>$4</b><p class="box">per loaf</p></div><nav id="n">Menu</nav><div class="box">Open</div><p>Ad</p>'
    assert utils.extract_page_text(html, '.box').splitlines() == ['Price $4', 'per loaf', 'Open']
    assert utils.extract_page_text(html, '#n') == 'Menu'
    assert utils.extract_page_text(html, '#none') == ''


def test_bad_selectors_raise_value_error():
    for bad in ('div[', 'p::text', '..x'):
        with pytest.raises(ValueError):
            utils.check_selector(bad)
    assert utils.check_selector('  ') is None


def test_controls_are_not_glued_together():
    assert utils.extract_page_text('<button>Buy</button><button>Sell</button>') == 'Buy Sell'


def test_selecting_a_pre_keeps_its_lines():
    assert utils.extract_page_text('<pre id="c">a\nb<b>\nc</b></pre>', '#c') == 'a\nb\nc'
    assert utils.extract_page_text('<pre>a\n<b>b\nc</b></pre>', 'b') == 'b\nc'


def test_a_long_page_is_compared_quickly_and_the_same_way():
    old = ['row %d' % i if i % 2 else '$%d' % (i % 150) for i in range(16000)]
    new = list(old)
    new[4000], new[9001] = '$999', 'row new'
    assert utils.compute_diff('\n'.join(old), '\n'.join(new)) == ('$999\nrow new', '$100\nrow 9001')
    # Prices all over the page: this took a minute.
    added, removed = utils.compute_diff('\n'.join(old), '\n'.join('$%d' % (i * 3 % 150) if x[0] == '$' else x for i, x in enumerate(old)))
    assert 'row' not in added + removed
