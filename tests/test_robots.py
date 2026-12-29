"""robots.txt rules, with examples from RFC 9309 and Google's documentation."""
import pytest

from src.robots import Rules


@pytest.mark.parametrize('rules, path, allowed', [
    ('Allow: /\nDisallow: /a', '/a/b', False),        # the longest rule wins, not the first
    ('Disallow: /\nAllow: /a', '/a', True),
    ('Disallow: /a\nAllow: /a', '/a', True),          # a tie goes to allow
    ('Disallow: /*.pdf$', '/x/y.pdf', False),
    ('Disallow: /*.pdf$', '/x/y.pdf?z=1', True),
    ('Disallow: /*?sort=', '/list?sort=up', False),
    ('Disallow: /*?sort=', '/list', True),
    ('Disallow: /a$', '/a', False),
    ('Disallow: /a$', '/ab', True),
    ('Disallow: /*a*a$', '/a', True),
    ('Disallow: /caf%c3%a9', '/café', False),
    ('Disallow: /%62%61%7a', '/baz', False),
    ('Disallow: /%7Ejoe', '/~joe', False),
    ('Disallow: /a%2fb', '/a/b', True),
    ('Disallow:', '/x', True),
    ('Disallow: /x # not this one', '/x', False),
])
def test_paths(rules, path, allowed):
    assert Rules('User-agent: *\n' + rules).can_fetch('Bot/1.0', 'https://r.example' + path) is allowed


def test_groups():
    rules = Rules('\ufeffUser-agent: *\nDisallow: /\n\nUser-agent: other\nUser-agent: LocalSiteWatcher\n'
                  'Crawl-delay: 2.5\nDisallow: /own\nSitemap: https://r.example/s.xml\nUser-agent: localsitewatcher\nDisallow: /more\n')
    ours = 'LocalSiteWatcher/1.0 (+https://example.org)'
    assert [rules.can_fetch(ours, 'https://r.example' + p) for p in ('/', '/own', '/more')] == [True, False, False]
    assert not rules.can_fetch('Someone', 'https://r.example/')
    assert rules.crawl_delay(ours) == 2.5 and rules.crawl_delay('Someone') is None
    assert Rules('').can_fetch(ours, 'https://r.example/x') and Rules('Disallow: /').can_fetch(ours, 'https://r.example/x')
    assert Rules('User-agent: *\nCrawl-delay: nan').crawl_delay(ours) is None


def test_a_hostile_pattern_is_quick():
    rules = Rules('User-agent: *\nDisallow: /' + '*a' * 2000 + 'b$')
    assert rules.can_fetch('x', 'https://r.example/' + 'a' * 5000)


def test_a_group_without_a_name_is_nobodys():
    assert Rules('User-agent: /bot\nDisallow: /\n\nUser-agent: *\nDisallow: /x').can_fetch('Bot', 'https://r.example/')


def test_many_agents_and_rules_stay_small():
    text = ''.join('User-agent: a%d\n' % (i % 50) for i in range(4000)) + 'User-agent: *\n' + 'Disallow: /x\n' * 4000
    rules = Rules(text + 'User-agent: *\nAllow: /x/y\nCrawl-delay: 3\n')
    assert sum(len(blocks) for blocks in rules._blocks.values()) == 52
    assert not rules.can_fetch('bot', 'https://r.example/x') and rules.can_fetch('bot', 'https://r.example/x/y')
    assert rules.crawl_delay('bot') == 3 and not rules.can_fetch('a7', 'https://r.example/x/y')
