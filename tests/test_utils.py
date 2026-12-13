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
