"""robots.txt rules as RFC 9309 has them.

urllib.robotparser takes the first rule that fits and knows no wildcards, so
"Disallow: /*?sort=" did nothing and "Allow: /" on top switched off every rule
below it. Here the longest rule wins, and * and a final $ work.
"""
import math
import re
import string
from urllib.parse import quote, urlsplit

UNRESERVED = string.ascii_letters + string.digits + '-._~'


def _norm(path):
    path = quote(path, safe="%/:?#[]@!$&'()*+,;=~")
    # %7E and ~ are the same letter; what stays encoded is compared in capitals.
    return re.sub('%([0-9a-f]{2})', lambda m: chr(int(m[1], 16)) if chr(int(m[1], 16)) in UNRESERVED else m[0].upper(), path, flags=re.I)


def _fits(pattern, path):
    end = pattern.endswith('$')
    first, *rest = (pattern[:-1] if end else pattern).split('*')
    if not path.startswith(first):
        return False
    if not rest:
        return not end or path == first
    pos = len(first)
    last = rest.pop() if end else ''
    for part in rest:
        at = path.find(part, pos)
        if at < 0:
            return False
        pos = at + len(part)
    return path.endswith(last) and len(path) - len(last) >= pos


class Rules:
    def __init__(self, text):
        self._groups = {}  # agent -> {'rules': [(allowed, pattern)], 'delay': float or None}
        agents, in_rules = [], False
        for line in (text or '').lstrip('\ufeff').splitlines():
            name, _, value = line.partition('#')[0].partition(':')
            name, value = name.strip().lower(), value.strip()
            if name == 'user-agent':
                if in_rules:
                    agents, in_rules = [], False
                agents.append(self._groups.setdefault(value.lower(), {'rules': [], 'delay': None}))
            elif name in ('allow', 'disallow'):
                in_rules = True
                if value:
                    for group in agents:
                        group['rules'].append((name == 'allow', _norm(value)))
            elif name == 'crawl-delay':
                in_rules = True
                try:
                    delay = float(value)
                except ValueError:
                    continue
                if math.isfinite(delay) and delay >= 0:
                    for group in agents:
                        group['delay'] = delay

    def _group(self, user_agent):
        """The group naming this agent most closely, else the one for *."""
        token = user_agent.split('/')[0].lower()
        named = [a for a in self._groups if a != '*' and a.split('/')[0] and a.split('/')[0] in token]
        return self._groups.get(max(named, key=len) if named else '*')

    def crawl_delay(self, user_agent):
        group = self._group(user_agent)
        return group['delay'] if group else None

    def can_fetch(self, user_agent, url):
        group = self._group(user_agent)
        parts = urlsplit(url)
        path = _norm((parts.path or '/') + ('?' + parts.query if parts.query else ''))
        fitting = [(len(pattern), allowed) for allowed, pattern in (group['rules'] if group else []) if _fits(pattern, path)]
        return max(fitting)[1] if fitting else True  # a tie goes to allow
