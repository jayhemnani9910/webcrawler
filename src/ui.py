from flask import Flask, render_template_string, abort, request, redirect, url_for, jsonify
from markupsafe import Markup, escape
from urllib.parse import quote
from . import db, utils
import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET
try:
  from prometheus_client import generate_latest, Counter, CollectorRegistry, CONTENT_TYPE_LATEST
  PROM_AVAILABLE = True
  registry = CollectorRegistry()
  SEARCH_COUNTER = Counter('wps_search_requests_total', 'Total search requests', registry=registry)
except Exception:
  PROM_AVAILABLE = False

app = Flask(__name__)


@app.after_request
def refuse_frames(response):
    """Another website could show the edit page in a frame, unseen, and have the owner
    click in it."""
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Content-Security-Policy'] = "frame-ancestors 'none'"
    return response

app.jinja_env.globals['site_name'] = db.site_name


@app.errorhandler(OverflowError)
def id_too_large(e):
    # An id past SQLite's integer range cannot exist; it raised a 500.
    return 'Not found', 404


def _require_admin():
    """Gate the /admin/* routes behind a shared secret.

    These routes read operational state and, in the case of crisis_mode, change
    it. They had no authentication of any kind, so anyone who could reach the
    port could flip crisis mode. The token comes from WPS_ADMIN_TOKEN; when that
    is unset the routes refuse rather than defaulting open, because an
    unconfigured deployment is exactly the one most likely to be exposed.

    Returns None when the caller is allowed, or a Flask response tuple to return.
    """
    import hmac as _hmac
    expected = os.environ.get('WPS_ADMIN_TOKEN')
    if not expected:
        return jsonify({'error': 'admin routes disabled: WPS_ADMIN_TOKEN is not set'}), 503
    supplied = request.headers.get('X-Admin-Token', '')
    if not _hmac.compare_digest(supplied.encode('utf-8'), expected.encode('utf-8')):
        return jsonify({'error': 'unauthorized'}), 401
    return None

def _page(title, body):
    """Wrap a page body in the shared shell: viewport meta, a little CSS, nav."""
    return '''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>''' + title + ''' - Website Watcher</title>
<style>
  body { font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; line-height: 1.5;
         max-width: 60rem; margin: 0 auto; padding: 16px; overflow-wrap: anywhere; }
  nav { margin-bottom: 1rem; padding-bottom: .5rem; border-bottom: 1px solid #ccc; }
  nav a { margin-right: 1rem; }
  input[type=text], input[name=q] { width: 100%; max-width: 40rem; box-sizing: border-box; }
  textarea { width: 100%; max-width: 40rem; box-sizing: border-box; font-family: ui-monospace, monospace; }
  input, button, select { font: inherit; padding: .25rem .5rem; }
  li { margin-bottom: .25rem; }
  .change { margin-bottom: 1.5rem; }
  .change pre { white-space: pre-wrap; margin: .25rem 0; padding: .5rem; border-left: 4px solid; }
  .change .removed { background: #fdecea; border-color: #b3261e; }
  .change .added { background: #e8f5e9; border-color: #2e7d32; }
  .facets { display: flex; flex-wrap: wrap; gap: 2rem; }
</style>
</head>
<body>
<nav><a href="/">Sites</a><a href="/changes">Changes</a><a href="/search">Search</a></nav>
''' + body + '''
</body>
</html>
'''


INDEX_TMPL = _page('Watched sites', '''
<h1>Watched sites</h1>
{% if not sites %}<p>No sites yet. Add one from the command line: <code>python -m src.main add-site https://example.com</code></p>{% endif %}
<ul>
{% for s in sites %}
  <li><a href="/site/{{s.id}}">{{site_name(s)}}</a> — pages: {{s.page_count}} — last crawled: {{s.last_crawled ~ ' UTC' if s.last_crawled else 'never'}} — status: {{s.status or 'ok'}}{{'' if s.active else ' (turned off)'}} — <a href="/site/{{s.id}}/edit">edit</a></li>
{% endfor %}
</ul>
''')

SITE_TMPL = _page('Site', '''
<h1>Site {{site_name(site)}}</h1>
<p>Last crawled: {{site.last_crawled ~ ' UTC' if site.last_crawled else 'never'}} — status: {{site.status or 'ok'}}{{'' if site.active else ' (turned off)'}} — <a href="/site/{{site.id}}/changes">changes</a> — <a href="/site/{{site.id}}/edit">edit</a></p>
{% if not site.use_browser and pages|selectattr('status', 'in', ('no text', 'no text in the watched part'))|list %}
<p>Pages marked "no text" are usually drawn by JavaScript. <a href="/site/{{site.id}}/edit">Load this site in a browser</a> to watch them.{% if site.css_selector %} Or the CSS selector finds nothing there.{% elif not site.whole_page %} Or they have no main article: watch the whole page then.{% endif %}</p>
{% endif %}
<h2>Pages</h2>
<ul>
{% for p in pages %}
  <li><a href="/page/{{p.id}}">{{p.normalized_url}}</a> — last archived: {{p.last_archived or 'never'}} — versions: {{p.versions}}{% if p.status != 'archived' %} — {{'not read yet' if p.status == 'pending' else p.status}}{% endif %}</li>
{% endfor %}
</ul>
<p><a href="/">Back</a></p>
''')

EDIT_TMPL = _page('Edit site', '''
<h1>Edit site {{site_name(site)}}</h1>
<form method="post">
  <input type="hidden" name="was" value="{{was}}">
  <label>Active: <input type="checkbox" name="active" {% if site.active %}checked{% endif %}></label><br>
  <label>User Agent: <input type="text" name="user_agent" value="{{site.user_agent or ''}}"></label><br>
  <label>Crawl Delay (seconds): <input type="number" name="crawl_delay" value="{{site.crawl_delay or 1}}"></label><br>
  <label>Text to watch:
  <select name="whole_page">
    <option value="1" {% if site.whole_page %}selected{% endif %}>Whole page</option>
    <option value="0" {% if not site.whole_page %}selected{% endif %}>Main article only</option>
  </select></label><br>
  <small>Main article only skips sidebars and footers, but can also skip tables and short boxes. Switching stores a new version of each page once.</small><br>
  <label>Load pages with:
  <select name="use_browser">
    <option value="0" {% if not site.use_browser %}selected{% endif %}>Plain requests</option>
    <option value="1" {% if site.use_browser %}selected{% endif %}>A headless browser</option>
  </select></label><br>
  <small>A browser is slower and needs playwright installed. Use it when pages show "no text" because JavaScript draws them.</small><br>
  <label>Only this part of the page (CSS selector): <input type="text" name="css_selector" value="{{site.css_selector or ''}}" placeholder="#price, .opening-hours"></label><br>
  <small>Leave empty for the text chosen above. A page without a match says so on the site page and stores nothing.</small><br>
  <label>Ignore when comparing (one regular expression per line):<br>
  <textarea name="ignore_patterns" rows="5" placeholder="Last updated: .*&#10;[\\d,.]+ views">{{site.ignore_patterns or ''}}</textarea></label><br>
  <small>Matching text is left out when a page is checked for changes, so dates and counters do not count. Stored versions keep the full text.</small><br>
  <input type="submit" value="Save">
</form>
<p><a href="/site/{{site.id}}">Back</a></p>
''')

SEARCH_TMPL = _page('Search', '''
<h1>Search</h1>
<form method="get" action="/search">
  <input name="q" value="{{q or ''}}">
  <input type="submit" value="Search">
</form>
{% if q and not total %}
  <p>No results for "{{q}}".</p>
{% endif %}
{% if total %}
  <h2>Results ({{total}})</h2>
  <div class="facets">
    <div style="min-width:160px">
      <h3>Facets</h3>
      <h4>Sites</h4>
      <ul>
      {% for sid,count in site_facets.items() %}
        <li><a href="/search?q={{q|urlencode}}&site={{sid}}{% if request.args.date %}&date={{request.args.date|urlencode}}{% endif %}">{{site_names.get(sid, 'Site '+sid|string)}}</a> ({{count}})</li>
      {% endfor %}
      </ul>
      <h4>By month</h4>
      <ul>
      {% for ym,count in date_facets.items() %}
        <li><a href="/search?q={{q|urlencode}}&date={{ym}}{% if request.args.site %}&site={{request.args.site|urlencode}}{% endif %}">{{ym}}</a> ({{count}})</li>
      {% endfor %}
      </ul>
    </div>
    <div>
      <ul>
      {% for r in results %}
        <li><a href="/version/{{r.page_version_id}}">{{r.url or 'page version ' ~ r.page_version_id}}</a> — {{r.archived_at}}<br>{{r.snippet}}</li>
      {% endfor %}
      </ul>
      <div style="margin-top:1rem">
        {% if page>1 %}
          <a href="/search?q={{q|urlencode}}{{filter_qs}}&page={{page-1}}&per_page={{per_page}}">Previous</a>
        {% endif %}
        &nbsp; Page {{page}} &nbsp;
        {% if page*per_page < total %}
          <a href="/search?q={{q|urlencode}}{{filter_qs}}&page={{page+1}}&per_page={{per_page}}">Next</a>
        {% endif %}
      </div>
    </div>
  </div>
{% endif %}
<p><a href="/">Back</a></p>
''')


@app.route('/')
def index():
    conn = db.get_conn()
    cur = conn.cursor()
    sites = cur.execute('SELECT s.*, COUNT(p.id) as page_count FROM Sites s LEFT JOIN Pages p ON p.site_id=s.id GROUP BY s.id').fetchall()
    conn.close()
    return render_template_string(INDEX_TMPL, sites=sites)


@app.route('/site/<int:site_id>')
def site_view(site_id):
    conn = db.get_conn()
    cur = conn.cursor()
    site = cur.execute('SELECT * FROM Sites WHERE id=?', (site_id,)).fetchone()
    if not site:
        conn.close()
        abort(404)
    pages = cur.execute('SELECT p.id, p.normalized_url, p.last_archived, p.status, (SELECT COUNT(*) FROM PageVersions pv WHERE pv.page_id=p.id) as versions FROM Pages p WHERE p.site_id=?', (site_id,)).fetchall()
    conn.close()
    return render_template_string(SITE_TMPL, site=site, pages=pages)


def _settings(site):
  """What the edit form saves, as the database has it."""
  return tuple(site[c] for c in ('active', 'user_agent', 'crawl_delay', 'whole_page', 'use_browser', 'css_selector', 'ignore_patterns'))


def _settings_mark(site):
  """Tells whether a form was made from the site and settings of now."""
  return hashlib.sha256(repr((site['root_url'], _settings(site))).encode()).hexdigest()[:16]


@app.route('/site/<int:site_id>/edit', methods=['GET', 'POST'])
def site_edit(site_id):
  conn = db.get_conn()
  cur = conn.cursor()
  site = cur.execute('SELECT * FROM Sites WHERE id=?', (site_id,)).fetchone()
  if not site:
    conn.close()
    abort(404)
  if request.method == 'POST':
    # The form changes what gets watched and needs no login, so any page open
    # in the owner's browser could post to it. Browsers send Origin (or at
    # least Referer) with a form POST; refuse one that comes from elsewhere.
    sender = request.headers.get('Origin') or request.headers.get('Referer')
    if sender and sender.partition('://')[2].partition('/')[0] != request.host:
      conn.close()
      abort(403, 'This form came from another address than the one this server is asked for. Behind a reverse proxy, '
                 'have it pass the Host header on (nginx: proxy_set_header Host $http_host;).')
    active = 1 if request.form.get('active') == 'on' else 0
    try:
      user_agent = utils.check_user_agent(request.form.get('user_agent'))
    except ValueError as e:
      conn.close()
      return str(e), 400
    try:
      crawl_delay = int(request.form.get('crawl_delay') or 1)
    except Exception:
      crawl_delay = 1
    # The crawler sleeps for this long between requests; keep it within an hour.
    crawl_delay = min(max(crawl_delay, 1), 3600)
    # A post without the field (a script written before it existed) keeps the patterns.
    ignore_patterns = request.form.get('ignore_patterns', site['ignore_patterns'])
    try:
      utils.compile_ignore_patterns(ignore_patterns)
    except ValueError as e:
      conn.close()
      return 'Not a valid regular expression: %s' % escape(str(e)), 400
    try:
      css_selector = utils.check_selector(request.form.get('css_selector', site['css_selector']))
    except ValueError as e:
      conn.close()
      return 'Not a valid CSS selector: %s' % escape(str(e)), 400
    whole_page = 1 if request.form.get('whole_page', str(site['whole_page'])) == '1' else 0
    use_browser = 1 if request.form.get('use_browser', str(site['use_browser'])) == '1' else 0
    ignore_patterns = (ignore_patterns or '').strip() or None
    new = (active, user_agent, crawl_delay, whole_page, use_browser, css_selector, ignore_patterns)
    # Saved from another tab since, or a new site that got the number of a removed one.
    # The same form sent twice is fine.
    if request.form.get('was', _settings_mark(site)) != _settings_mark(site) and new != _settings(site):
      conn.close()
      return 'Not saved: this form is older than the settings the site has now. <a href="/site/%d/edit">Open it again</a>.' % site_id, 409
    cur.execute('UPDATE Sites SET active=?, user_agent=?, crawl_delay=?, whole_page=?, use_browser=?, css_selector=?, ignore_patterns=? WHERE id=?',
                (*new, site_id))
    if (whole_page, use_browser, css_selector) != (site['whole_page'], site['use_browser'], site['css_selector']):
      db.read_pages_anew(cur, site)
    elif ignore_patterns != site['ignore_patterns']:
      # A change the old patterns hid must not stay hidden behind "not modified".
      cur.execute('UPDATE Pages SET etag=NULL, last_modified=NULL WHERE site_id=?', (site_id,))
    conn.commit()
    conn.close()
    return redirect(url_for('site_view', site_id=site_id))
  conn.close()
  return render_template_string(EDIT_TMPL, site=site, was=_settings_mark(site))


def _snippet_html(snippet):
  """Escape the snippet text, then turn the FTS <b> match markers back into tags."""
  html = str(escape(snippet or ''))
  return Markup(re.sub('&lt;b&gt;(.*?)&lt;/b&gt;', r'<b>\1</b>', html, flags=re.DOTALL))  # pairs only: a page can say <b> itself


@app.route('/search')
def search():
  if PROM_AVAILABLE:
    SEARCH_COUNTER.inc()
  q = request.args.get('q')
  results = []
  try:
    page = int(request.args.get('page') or 1)
  except ValueError:
    page = 1
  try:
    per_page = int(request.args.get('per_page') or 10)
  except ValueError:
    per_page = 10
  # An offset past SQLite's integer range raised OverflowError (a 500).
  page = min(max(page, 1), 10000)
  per_page = min(max(per_page, 1), 100)
  # Whitespace only is no query; it used to fall through to a LIKE '% %' scan.
  q = (q or '').strip() or None
  if q:
    # optional filters
    site_filter = request.args.get('site')
    date_filter = request.args.get('date')
    # basic input validation
    if len(q) > 200:
      return render_template_string('<p>Query too long</p>'), 400
    try:
      site_id = int(site_filter) if site_filter else None
    except ValueError:
      site_id = None
    # Total, facets and the page shown all come from SQL over every match.
    # They used to be counted in Python over the first 200 rows only.
    total, site_facets, date_facets = db.search_counts(q, site_id=site_id, date_prefix=date_filter or None)
    rows = db.search_page_versions(q, limit=per_page, offset=(page - 1) * per_page,
                                   site_id=site_id, date_prefix=date_filter or None)
    for r in rows:
      results.append({
        'page_version_id': r['page_version_id'],
        'content_hash': r['content_hash'],
        'site_id': r['site_id'],
        'archived_at': r['archived_at'],
        'snippet': _snippet_html(r['snippet']),
        'url': r['url'],
      })
  else:
    total, site_facets, date_facets = 0, {}, {}
  # map site ids to normalized_root for display
  site_names = {}
  if total:
    conn = db.get_conn()
    for s in conn.execute('SELECT * FROM Sites').fetchall():
      site_names[s['id']] = db.site_name(s)
    conn.close()
  # Paging links keep the active site and month filters.
  filter_qs = ''
  if q:
    filter_qs = ''.join('&%s=%s' % (k, quote(request.args[k])) for k in ('site', 'date') if request.args.get(k))
  return render_template_string(SEARCH_TMPL, q=q, results=results, site_facets=site_facets, date_facets=date_facets, site_names=site_names, page=page, per_page=per_page, total=total, filter_qs=filter_qs)


VERSION_TMPL = _page('Page version', '''
<h1>{{v.url or 'Page version ' ~ v.id}}</h1>
<p>Stored {{v.archived_at}}{% if v.url and v.url.startswith(('http://', 'https://')) %} — <a href="{{v.url}}" rel="noopener noreferrer">open live page</a>{% endif %}</p>
<p>
  {% if prev_id %}<a href="/version/{{prev_id}}">Older version</a>{% else %}Oldest version{% endif %}
  &nbsp;|&nbsp;
  {% if next_id %}<a href="/version/{{next_id}}">Newer version</a>{% else %}Newest version{% endif %}
</p>
<pre style="white-space: pre-wrap">{{v.content_text}}</pre>
<p><small>SHA-256 {{v.content_hash}} — {{'signed' if v.signature else 'not signed'}}</small></p>
<p><a href="/site/{{v.site_id}}">Back to site</a></p>
''')


PAGE_TMPL = _page('Page history', '''
<h1>{{page.url}}</h1>
<p>{{versions|length}} stored version{{'' if versions|length == 1 else 's'}}, newest first.</p>
<ul>
{% for v in versions %}
  <li><a href="/version/{{v.id}}">{{v.archived_at}}</a> — {{v.content_hash[:12]}}</li>
{% endfor %}
</ul>
<p><a href="/site/{{page.site_id}}">Back to site</a></p>
''')


@app.route('/page/<int:page_id>')
def page_view(page_id):
    conn = db.get_conn()
    cur = conn.cursor()
    page = cur.execute('SELECT * FROM Pages WHERE id=?', (page_id,)).fetchone()
    if not page:
        conn.close()
        abort(404)
    versions = cur.execute('SELECT id, archived_at, content_hash FROM PageVersions WHERE page_id=? ORDER BY id DESC', (page_id,)).fetchall()
    conn.close()
    return render_template_string(PAGE_TMPL, page=page, versions=versions)


CHANGES_TMPL = _page('Changes', '''
<h1>Changes{% if site %} on {{site_name(site)}}{% endif %}</h1>
{% if not changes %}<p>{{'No more changes.' if page > 1 else 'No changes yet. A change shows up here when a crawl finds different text on a page it has seen before.'}}</p>{% endif %}
{% for c in changes %}
<div class="change">
  <a href="/page/{{c.page_id}}">{{c.url or 'page ' ~ c.page_id}}</a><br>
  <small>{{c.detected_at[:16]|replace('T', ' ')}} UTC — <a href="/version/{{c.page_version_old_id}}">before</a> — <a href="/version/{{c.page_version_new_id}}">after</a></small>
  {% if c.removed_text %}<pre class="removed" aria-label="Removed">{% for line in c.removed_text.splitlines() %}- {{line}}
{% endfor %}</pre>{% endif %}
  {% if c.added_text %}<pre class="added" aria-label="Added">{% for line in c.added_text.splitlines() %}+ {{line}}
{% endfor %}</pre>{% endif %}
  {% for url in c.images %}<small>New image: {{url}}</small><br>{% endfor %}
</div>
{% endfor %}
<p>{% if page > 1 %}<a href="?page={{page - 1}}">Newer</a>{% endif %} {% if more %}<a href="?page={{page + 1}}">Older</a>{% endif %}</p>
<p><a href="{{'/site/%d'|format(site.id) if site else '/'}}">Back</a> — <a href="/feed.atom{{'?site=%d'|format(site.id) if site else ''}}">Atom feed</a></p>
''')

CHANGES_PER_PAGE = 20


def _site_or_404(site_id):
    conn = db.get_conn()
    site = conn.execute('SELECT * FROM Sites WHERE id=?', (site_id,)).fetchone()
    conn.close()
    return site or abort(404)


@app.route('/changes')
@app.route('/site/<int:site_id>/changes')
def changes_view(site_id=None):
    site = _site_or_404(site_id) if site_id is not None else None
    page = min(max(request.args.get('page', 1, type=int), 1), 10000)
    # One extra row tells whether there is an older page.
    rows = db.recent_changes(site_id, CHANGES_PER_PAGE + 1, (page - 1) * CHANGES_PER_PAGE)
    changes = [{**r, 'images': json.loads(r['new_image_urls'] or '[]')} for r in rows[:CHANGES_PER_PAGE]]
    return render_template_string(CHANGES_TMPL, site=site, changes=changes, page=page, more=len(rows) > CHANGES_PER_PAGE)


@app.route('/feed.atom')
def feed():
    """The latest changes as an Atom feed, for one site with ?site=<id>."""
    site_id = request.args.get('site', type=int)
    if request.args.get('site') and site_id is None:
        abort(404)
    site = _site_or_404(site_id) if site_id is not None else None
    atom = 'http://www.w3.org/2005/Atom'
    ET.register_namespace('', atom)

    def add(parent, tag, text=None, **attrs):
        el = ET.SubElement(parent, '{%s}%s' % (atom, tag), attrs)
        # Characters XML forbids would make the whole feed unreadable.
        el.text = text and re.sub('[^\\t\\n\\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]', '', text)

    root = ET.Element('{%s}feed' % atom)
    rows = db.recent_changes(site_id, 50)
    add(root, 'title', 'Changes on ' + db.site_name(site) if site else 'Website Watcher changes')
    add(root, 'id', request.url)
    add(root, 'link', rel='self', href=request.url)
    add(root, 'updated', (rows[0]['detected_at'] if rows else '1970-01-01T00:00:00') + 'Z')
    add(ET.SubElement(root, '{%s}author' % atom), 'name', 'Website Watcher')
    for r in rows:
        entry = ET.SubElement(root, '{%s}entry' % atom)
        link = url_for('version_view', version_id=r['page_version_new_id'], _external=True)
        add(entry, 'title', r['url'] or 'page %s' % r['page_id'])
        add(entry, 'id', link)
        add(entry, 'link', href=link)
        add(entry, 'updated', r['detected_at'] + 'Z')
        lines = ['- ' + x for x in (r['removed_text'] or '').splitlines()] + ['+ ' + x for x in (r['added_text'] or '').splitlines()]
        add(entry, 'content', '\n'.join(lines) or 'New images', type='text')
    return ET.tostring(root, encoding='utf-8', xml_declaration=True), 200, {'Content-Type': 'application/atom+xml; charset=utf-8'}


@app.route('/version/<int:version_id>')
def version_view(version_id):
    conn = db.get_conn()
    cur = conn.cursor()
    v = cur.execute('SELECT pv.*, p.url FROM PageVersions pv LEFT JOIN Pages p ON p.id = pv.page_id WHERE pv.id=?', (version_id,)).fetchone()
    if not v:
        conn.close()
        abort(404)
    prev_row = cur.execute('SELECT id FROM PageVersions WHERE page_id=? AND id<? ORDER BY id DESC LIMIT 1', (v['page_id'], version_id)).fetchone()
    next_row = cur.execute('SELECT id FROM PageVersions WHERE page_id=? AND id>? ORDER BY id LIMIT 1', (v['page_id'], version_id)).fetchone()
    conn.close()
    return render_template_string(VERSION_TMPL, v=v, prev_id=prev_row and prev_row['id'], next_id=next_row and next_row['id'])


@app.route('/health')
def health():
    # basic health: DB accessible
    try:
        conn = db.get_conn()
        # A real table: SQLite makes a new, empty file when the database is gone.
        conn.execute('SELECT 1 FROM Sites LIMIT 1').fetchone()
        conn.close()
        return jsonify({'status': 'ok'})
    except Exception:
        return jsonify({'status': 'error'}), 500


@app.route('/metrics')
def metrics():
    if not PROM_AVAILABLE:
        return 'Prometheus client not installed', 503
    # expose metrics
    return generate_latest(registry), 200, {'Content-Type': CONTENT_TYPE_LATEST}


@app.route('/admin/metrics')
def admin_metrics():
    denied = _require_admin()
    if denied:
        return denied
    # aggregate counts from DB
    conn = db.get_conn()
    cur = conn.cursor()
    sites = cur.execute('SELECT COUNT(*) as c FROM Sites').fetchone()['c']
    pages = cur.execute('SELECT COUNT(*) as c FROM Pages').fetchone()['c']
    pvs = cur.execute('SELECT COUNT(*) as c FROM PageVersions').fetchone()['c']
    changes = cur.execute('SELECT COUNT(*) as c FROM Changes').fetchone()['c']
    conn.close()
    return jsonify({'sites': sites, 'pages': pages, 'page_versions': pvs, 'changes': changes})


@app.route('/admin/global_preservation_health')
def global_preservation_health():
    denied = _require_admin()
    if denied:
        return denied
    conn = db.get_conn()
    cur = conn.cursor()
    # aggregate preservation metrics
    avg_survival = cur.execute('SELECT AVG(knowledge_survival_rate) as avg FROM PreservationMetrics').fetchone()['avg']
    top_sites = cur.execute('SELECT id, normalized_root, cultural_significance_score FROM Sites ORDER BY cultural_significance_score DESC LIMIT 10').fetchall()
    forest_count = cur.execute('SELECT COUNT(*) as c FROM MerkleForest').fetchone()['c']
    conn.close()
    top = [{'id': s['id'], 'root': s['normalized_root'], 'score': s['cultural_significance_score']} for s in top_sites]
    return jsonify({'avg_knowledge_survival_rate': avg_survival or 0.0, 'top_sites_by_cultural_significance': top, 'merkle_forest_count': forest_count})


@app.route('/admin/crisis_mode', methods=['GET', 'POST'])
def admin_crisis_mode():
    denied = _require_admin()
    if denied:
        return denied
    conn = db.get_conn()
    cur = conn.cursor()
    if request.method == 'POST':
        json_body = request.get_json(silent=True) if request.is_json else None
        if request.is_json and not isinstance(json_body, dict):
            conn.close()
            return jsonify({'error': 'JSON body must be an object'}), 400
        action = request.form.get('action') or (json_body.get('action') if json_body else None)
        note = request.form.get('note') or (json_body.get('note') if json_body else None)
        if action == 'activate':
            cur.execute("INSERT INTO CrisisStatus (active, activated_at, note) VALUES (1, datetime('now'), ?)", (note,))
            conn.commit()
            conn.close()
            return jsonify({'status': 'activated'})
        elif action == 'deactivate':
            cur.execute("INSERT INTO CrisisStatus (active, activated_at, note) VALUES (0, datetime('now'), ?)", (note,))
            conn.commit()
            conn.close()
            return jsonify({'status': 'deactivated'})
        else:
            conn.close()
            return jsonify({'error': 'unknown action'}), 400
    # GET: return last crisis status
    row = cur.execute('SELECT * FROM CrisisStatus ORDER BY id DESC LIMIT 1').fetchone()
    conn.close()
    if not row:
        return jsonify({'active': False})
    return jsonify({'active': bool(row['active']), 'activated_at': row['activated_at'], 'note': row['note']})


@app.route('/api/search')
def api_search():
  q = (request.args.get('q') or '').strip()
  if not q:
    return {'results': []}
  if len(q) > 200:
    return {'error': 'query too long'}, 400
  # A filter that is not a number must not quietly search everything instead.
  try:
    site_id = int(request.args['site']) if request.args.get('site') else None
    limit = min(max(int(request.args.get('limit') or 100), 1), 100)
    offset = min(max(int(request.args.get('offset') or 0), 0), 10**6)
  except ValueError:
    return {'error': 'site, limit and offset must be numbers'}, 400
  date = request.args.get('date') or None
  total = db.search_counts(q, site_id=site_id, date_prefix=date)[0]
  rows = db.search_page_versions(q, limit=limit, offset=offset, site_id=site_id, date_prefix=date)
  out = []
  for r in rows:
    out.append({
      'page_version_id': r['page_version_id'],
      'content_hash': r['content_hash'],
      'site_id': r['site_id'],
      'archived_at': r['archived_at'],
      'snippet': r['snippet'],
      'page_id': r['page_id'],
      'url': r['url'],
    })
  return {'results': out, 'total': total}


@app.route('/api/merkle/push', methods=['POST'])
def api_merkle_push():
    data = request.get_json(force=True)
    if not data or not isinstance(data, dict):
        return {'error': 'no data'}, 400
    delta = data.get('delta')
    signature = data.get('signature')
    if not delta or not signature:
        return {'error': 'delta and signature required'}, 400
    # verify and check sequence ordering
    from .merkle_sync import verify_delta, store_delta, apply_delta
    try:
        ok = verify_delta(delta, signature)
    except Exception as e:
        return {'error': 'verify-failed', 'detail': str(e)}, 400
    if not ok:
        return {'error': 'invalid signature'}, 400
    # simple ordering checks: validate lamport and sequence if present
    seq = delta.get('sequence') or 0
    lam = delta.get('lamport') or 0
    site_id = delta.get('site_id')
    if seq or lam:
        conn = db.get_conn()
        cur = conn.cursor()
        row = cur.execute('SELECT MAX(sequence) as m, MAX(lamport) as lm FROM MerkleDeltas WHERE site_id=?', (site_id,)).fetchone()
        conn.close()
        current = row['m'] or 0
        current_lam = row['lm'] or 0
        # reject obvious replays
        if seq and seq <= current:
            return {'error': 'obsolete sequence', 'current': current}, 409
        if lam and lam <= current_lam:
            return {'error': 'obsolete lamport', 'current_lam': current_lam}, 409
    # store delta
    try:
        vid = store_delta(delta, signature)
    except Exception as e:
        return {'error': 'store-failed', 'detail': str(e)}, 500
    # apply delta (best-effort)
    applied = False
    try:
        applied = apply_delta(delta)
    except Exception:
        applied = False
    return {'stored_id': vid, 'applied': bool(applied)}


@app.route('/api/merkle/pull')
def api_merkle_pull():
    site = request.args.get('site')
    if not site:
        return {'error': 'site required'}, 400
    conn = db.get_conn()
    cur = conn.cursor()
    row = cur.execute('SELECT * FROM MerkleForest WHERE site_id=? ORDER BY last_updated DESC LIMIT 1', (site,)).fetchone()
    conn.close()
    if not row:
        return {'site_id': site, 'root': '', 'tree_blob': {}}
    return {'site_id': row['site_id'], 'root': row['tree_root'], 'tree_blob': json.loads(row['tree_blob'])}
