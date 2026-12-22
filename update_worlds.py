#!/usr/bin/env python3
"""Refresh original profile visuals from verified public GitHub data (stdlib only)."""

import argparse
import collections
import concurrent.futures
import datetime
import html
from html.parser import HTMLParser
import json
import math
import os
from pathlib import Path
import random
import re
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree

OWNER = "Aryan1396"
API = "https://api.github.com"
GITHUB = "https://github.com"
NAMES = re.compile(r"/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)\Z")
SHORT_NAMES = {
    "seatlock": ("SeatLock", "Booking"),
    "tenanthub": ("TenantHub", "Multi-tenant SaaS"),
    "syncdocs": ("SyncDocs", "Collaboration"),
    "podcastr-main": ("Podcastr", "AI podcasts"),
    "trackexpenses": ("TrackExpenses", "Expense tracker"),
    "slotline-scheduler": ("Slotline Scheduler", "Scheduling"),
}

class InvalidSource(RuntimeError):
    """An upstream response is missing or does not match the required public data."""


class GitHubRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        origin = urlsplit(req.full_url)
        destination = urlsplit(newurl)
        if origin.scheme != "https" or destination.scheme != "https" or origin.netloc != destination.netloc:
            raise InvalidSource(f"Unexpected redirect from {req.full_url}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def get(url, api=False):
    headers = {"User-Agent": "Aryan1396-profile-worlds/1.0", "Accept-Language": "en-US,en;q=0.9"}
    if api:
        headers["Accept"] = "application/vnd.github+json"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
        token = os.environ.get("GITHUB_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    for attempt in range(3):
        try:
            with build_opener(GitHubRedirect()).open(Request(url, headers=headers), timeout=20) as response:
                if response.geturl().split("/")[2] != url.split("/")[2]:
                    raise InvalidSource(f"Unexpected redirect from {url}")
                result = response.read(12_000_001)
                if len(result) > 12_000_000:
                    raise InvalidSource(f"Unexpectedly large GitHub response for {url}")
                return result.decode("utf-8")
        except HTTPError as error:
            # Do not retry auth/forbidden responses or hammer an API limit.
            if error.code < 500 or attempt == 2:
                raise InvalidSource(f"HTTP {error.code} from {url}") from error
        except (URLError, TimeoutError) as error:
            if attempt == 2:
                raise InvalidSource(f"Could not retrieve {url}: {error}") from error
        time.sleep(2 ** attempt)
    raise InvalidSource(f"Could not retrieve {url}")


class CalendarParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cells = {}
        self.tips = {}
        self.tip = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "td" and "ContributionCalendar-day" in (a.get("class") or "").split():
            key = a.get("id") or ""
            m = re.fullmatch(r"contribution-day-component-([0-6])-([0-9]{1,2})", key)
            if not m or key in self.cells or not a.get("data-date"):
                raise InvalidSource("Malformed or duplicate GitHub contribution calendar cell")
            self.cells[key] = (datetime.date.fromisoformat(a["data-date"]), int(m[2]), int(m[1]))
        elif tag == "tool-tip" and (a.get("for") or "").startswith("contribution-day-component-"):
            self.tip, self.parts = a["for"], []

    def handle_data(self, data):
        if self.tip is not None:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "tool-tip" and self.tip is not None:
            m = re.fullmatch(r"([\d,]+|No) contributions? on .+\.", "".join(self.parts).strip(), re.S)
            if self.tip in self.tips or not m:
                raise InvalidSource("Missing, duplicate, or invalid contribution tooltip")
            self.tips[self.tip] = int(m[1].replace(",", "")) if m[1] != "No" else 0
            self.tip = None


def parse_calendar(markup):
    p = CalendarParser()
    p.feed(markup)
    p.close()
    if p.cells.keys() != p.tips.keys() or not 365 <= len(p.cells) <= 373:
        raise InvalidSource(f"Incomplete calendar: {len(p.cells)} cells and {len(p.tips)} counts")
    days = sorted((*v, p.tips[k]) for k, v in p.cells.items())
    d0 = days[0][0]
    if any(day != d0 + datetime.timedelta(days=i) for i, (day, _, _, _) in enumerate(days)):
        raise InvalidSource("Contribution dates are not unique and consecutive")
    # GitHub's rows begin Sunday; verify calendar geometry before drawing.
    sunday = d0 - datetime.timedelta(days=(d0.weekday() + 1) % 7)
    if any(((day - sunday).days // 7, (day - sunday).days % 7) != (week, dow)
           for day, week, dow, _ in days):
        raise InvalidSource("GitHub calendar dates and grid coordinates disagree")
    return [(day.isoformat(), week, dow, count) for day, week, dow, count in days]


class ProfileParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.has_pins_list = False
        self.pins = []
        self.has_popular = False
        self.heading = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "ol" and "js-pinned-items-reorder-list" in (a.get("class") or "").split():
            self.has_pins_list = True
        if tag == "h2":
            self.heading, self.parts = True, []
        if tag == "a" and a.get("data-hydro-click"):
            try:
                payload = json.loads(a["data-hydro-click"]).get("payload", {})
            except (json.JSONDecodeError, AttributeError):
                return
            if payload.get("target") == "PINNED_REPO":
                result = NAMES.fullmatch(a.get("href") or "")
                if not result:
                    raise InvalidSource("Public profile pin does not link to a GitHub repository")
                item = f"{result[1]}/{result[2]}"
                if item not in self.pins:
                    self.pins.append(item)

    def handle_data(self, data):
        if self.heading:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "h2" and self.heading:
            if "popular repositories" in " ".join("".join(self.parts).split()).lower():
                self.has_popular = True
            self.heading = False


def parse_pin_list(markup, repos):
    p = ProfileParser()
    p.feed(markup)
    p.close()
    if p.has_pins_list and 1 <= len(p.pins) <= 6:
        return p.pins, "public pins"
    if not p.pins and p.has_popular:
        candidates = [r for r in repos if not r["fork"] and r["name"].casefold() != OWNER.casefold()]
        recent = sorted(candidates, key=lambda r: (r["pushed_at"] or "", r["full_name"]), reverse=True)
        if recent:
            return [r["full_name"] for r in recent[:6]], "recent original public repositories"
    raise InvalidSource("Could not verify public profile pins or a no-pins profile")


def load_public_repos(fixtures):
    output = []
    for page in range(1, 31):
        if fixtures:
            data = json.loads((fixtures / "repos.json").read_text(encoding="utf8"))
        else:
            data = json.loads(get(f"{API}/users/{OWNER}/repos?per_page=100&type=owner&page={page}", api=True))
        if not isinstance(data, list):
            raise InvalidSource("GitHub repositories endpoint did not return a list")
        output.extend(data)
        if fixtures or len(data) < 100:
            break
    else:
        raise InvalidSource("Repository page cap reached; cannot guarantee total coverage")
    if not output:
        raise InvalidSource("No public repositories returned for this profile")
    names = set()
    for row in output:
        if (not isinstance(row, dict) or not isinstance(row.get("full_name"), str)
            or not NAMES.fullmatch("/" + row["full_name"])
            or row["full_name"].split("/")[0].casefold() != OWNER.casefold()
            or row.get("private") is not False or row.get("visibility", "public") != "public"
            or not isinstance(row.get("fork"), bool)
            or not isinstance(row.get("name"), str)
            or row["name"] != row["full_name"].split("/")[1]
            or not isinstance(row.get("pushed_at"), (str, type(None)))):
            raise InvalidSource("Unexpected repository record, ownership or visibility")
        folded = row["full_name"].casefold()
        if folded in names:
            raise InvalidSource(f"Duplicate repository in paginated response: {row['full_name']}")
        names.add(folded)
    return output


def load_languages(repos, fixtures):
    # Include every detectable non-fork public code repository. Missing responses
    # are errors, never zeros; an explicitly empty language map is valid but is
    # rejected here for a repo that the repo API says has detected code.
    original = sorted((r for r in repos if not r["fork"] and r.get("language") and r["name"].casefold() != OWNER.casefold()), key=lambda r:r["full_name"])

    def per_repo(r):
        n = r["name"]
        if fixtures:
            raw = (fixtures / "languages" / f"{n}.json").read_text(encoding="utf8")
        else:
            raw = get(f"{API}/repos/{OWNER}/{quote(n,safe='')}/languages", api=True)
        info = json.loads(raw)
        if (not isinstance(info, dict) or not info
            or any(not isinstance(k,str) or not k or type(v) is not int or v < 0 for k,v in info.items())
            or not any(info.values())):
            raise InvalidSource(f"Unexpected language breakdown for {n}")
        return info

    contents = collections.Counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        for info in pool.map(per_repo, original):
            contents.update(info)
    if not contents or sum(contents.values()) <= 0:
        raise InvalidSource("No verified public source code language bytes")
    return original, contents


def read_sources(fixtures):
    if fixtures:
        cal = (fixtures / "calendar.html").read_text(encoding="utf8")
        prof = (fixtures / "profile.html").read_text(encoding="utf8")
    else:
        # Only send authentication to api.github.com, never to public HTML endpoints.
        cal = get(f"{GITHUB}/users/{OWNER}/contributions")
        prof = get(f"{GITHUB}/{OWNER}")
    all_days = parse_calendar(cal)
    public_repos = load_public_repos(fixtures)
    pins, pin_source = parse_pin_list(prof, public_repos)
    original, languages = load_languages(public_repos, fixtures)
    return all_days, public_repos, pins, pin_source, original, languages


def save_if_changed(out, outputs):
    # Render and parse every SVG before touching any destination. If GitHub or the
    # renderer fails above, the prior good versions remain intact.
    for name, data in outputs.items():
        if name.endswith(".svg"):
            root = ElementTree.fromstring(data)
            if root.tag != "{http://www.w3.org/2000/svg}svg":
                raise InvalidSource(f"Renderer produced the wrong document type for {name}")
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".world-refresh-", dir=out) as temporary:
        for name, data in outputs.items():
            (Path(temporary)/name).write_text(data, encoding="utf8")
        changed = []
        for name, data in outputs.items():
            dest = out / name
            if dest.is_file() and dest.read_bytes() == data.encode("utf8"):
                continue
            os.replace(Path(temporary)/name, dest)
            changed.append(name)
    return changed


esc=lambda s:html.escape(str(s))
def gradient(id,colors,radial=False):
    typ='radialGradient' if radial else 'linearGradient'
    attr='cx="38%" cy="26%" r="82%"' if radial else 'x1="0%" y1="0%" x2="100%" y2="100%"'
    return f'<{typ} id="{id}" {attr}>'+''.join(f'<stop offset="{i/(len(colors)-1):.3f}" stop-color="{c}"/>' for i,c in enumerate(colors))+f'</{typ}>'
def txt(x,y,s,size=16,fill='#d0d9db',w=400,extra=''):
    return f'<text x="{x}" y="{y}" fill="{fill}" font-size="{size}" font-weight="{w}" {extra}>{esc(s)}</text>'
def mono(x,y,s,size=10,fill='#93adb0',w=600,extra=''):
    return txt(x,y,s,size,fill,w,f'font-family="ui-monospace,SFMono-Regular,Consolas,Liberation Mono,monospace" letter-spacing="1.15" {extra}')
def line(x1,y1,x2,y2,col,sw=1,extra=''):
    return f'<path d="M{x1} {y1}L{x2} {y2}" fill="none" stroke="{col}" stroke-width="{sw}" {extra}/>'
def circ(x,y,r,col,extra=''):
    return f'<circle cx="{x:.2f}" cy="{y:.2f}" r="{r:.2f}" fill="{col}" {extra}/>'
def poly(pts,col,extra=''):
    return f'<polygon fill="{col}" points="'+' '.join(f'{x:.2f},{y:.2f}' for x,y in pts)+f'" {extra}/>'
def start(H,title,desc,bg,defs='',css=''):
    return [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 {H}" width="960" height="{H}" role="img" aria-labelledby="ttl dsc" font-family="system-ui,Segoe UI,Arial,sans-serif">',f'<title id="ttl">{esc(title)}</title><desc id="dsc">{esc(desc)}</desc>',f'<defs>{gradient("bg",bg)}<clipPath id="clip"><rect x="1" y="1" width="958" height="{H-2}" rx="18"/></clipPath>{defs}</defs>',f'<style>{css}@media(prefers-reduced-motion:reduce){{*{{animation:none!important}}}}</style>',f'<rect x=".5" y=".5" width="959" height="{H-1}" rx="18" fill="url(#bg)" stroke="#30414b"/><g clip-path="url(#clip)">']
def end(s):
    s.append('</g></svg>')
    return ''.join(s)
def heading(s,idx,kicker,title,tone):
    s.append(mono(29,33,f'{idx} / {kicker}',10,tone));s.append(txt(29,66,title,30,'#f4f6f4',700))


def render_city(all_days):
    start_day,end_day=all_days[0][0],all_days[-1][0]
    total=sum(x[3] for x in all_days)
    active=sum(x[3]>0 for x in all_days)
    high=max(x[3] for x in all_days)
    fdate=lambda d:datetime.date.fromisoformat(d).strftime('%d %b %Y').lstrip('0')
    date_display=fdate(start_day)+' – '+fdate(end_day)
    css='.glint{animation:windows 5.2s ease-in-out infinite}@keyframes windows{0%,100%{opacity:.45}50%{opacity:1}}'
    s=start(310,'Contribution City',f'{total} GitHub contributions on {active} active days, {date_display}. Each plot is one day and each tower is proportional to that day’s contribution count. Peak daily count {high}.',['#161b22','#0c131b'],'',css)
    for y in [48,88,128,168,208,248]:
        s.append(line(309,y,931,y,'#2a394d',.65,'opacity=".40" stroke-dasharray="2 7"'))
    s.append(mono(873,33,'GITHUB',10,'#9d9da7'))
    heading(s,'01','GITHUB ACTIVITY','Contribution City','#e6b675')
    s.append(txt(28,133,str(total),57,'#f6cd91',770))
    s.append(txt(31,157,'contributions · public snapshot',13,'#cbd4dc',480))
    s.append(line(30,181,275,181,'#425063'))
    s.append(txt(31,204,f'{active} active days',15,'#e1e8eb',600))
    s.append(txt(31,228,f'{high} on the busiest day',15,'#e1e8eb',600))
    s.append(mono(31,268,'1 PLOT = 1 DAY',10,'#e6b675'))
    s.append(txt(31,289,date_display,11,'#9faebc'))
    def plot(w,d):
        # Oblique projection: east (+x, +y), south (−x, +y).
        return 371+w*10.10-d*8.25,132+w*1.80+d*7.0
    height_unit = min(7.0, min((plot(w, d)[1] - 79) / n for _, w, d, n in all_days if n) if active else 7.0)
    days=sorted(all_days,key=lambda q:(q[1]*1.8+q[2]*7,q[1]))
    A=(9.5,1.62); B=(-7.76,6.57)
    for date,w,d,n in days:
        X,Y=plot(w,d)
        a=(X,Y);b=(X+A[0],Y+A[1]);c=(X+A[0]+B[0],Y+A[1]+B[1]);e=(X+B[0],Y+B[1])
        s.append(poly([a,b,c,e], '#1c2b3d' if not n else '#54422e', 'stroke="#34485a" stroke-width=".38"'))
    for date,w,d,n in days:
        if not n: continue
        X,Y=plot(w,d);h=n*height_unit+2
        a=(X,Y);b=(X+A[0],Y+A[1]);c=(X+A[0]+B[0],Y+A[1]+B[1]);e=(X+B[0],Y+B[1])
        aa,bb,cc,ee=[(x,y-h) for x,y in (a,b,c,e)]
        bright=n>=8
        s.append(f'<g><title>{esc(date)}: {n} {("contribution" if n==1 else "contributions")}</title>')
        s.append(poly([e,c,cc,ee],'#916443' if bright else '#6c4d3b'))
        s.append(poly([b,c,cc,bb],'#be824a' if bright else '#956645'))
        s.append(poly([aa,bb,cc,ee],'#f4c689' if bright else '#dbab74','stroke="#f7cc99" stroke-width=".38"'))
        if n>=3:
            for j in range(4,int(h)-2,8):
                s.append(poly([(ee[0]+1.32,ee[1]+j),(ee[0]+2.8,ee[1]+j+.24),(ee[0]+2.8,ee[1]+j+2.2),(ee[0]+1.32,ee[1]+j+1.94)],'#ffde9e',f'class="glint" style="animation-delay:-{(w/7+j/9)%5:.2f}s"'))
        s.append('</g>')
    months = {}
    for date, week, _, _ in all_days:
        months.setdefault(date[:7], week)
    month_labels = list(months.items())[1::3]
    last_month = list(months.items())[-1]
    if not month_labels or last_month[1]-month_labels[-1][1]>4:
        month_labels.append(last_month)
    for month, week in month_labels:
        x, y = plot(week, 7.35)
        day = datetime.date.fromisoformat(month + '-01')
        s.append(mono(round(x-6),round(y+15),day.strftime('%b').upper(),8,'#9aafbf'))
    return end(s)


def motion_rule(name, duration, samples, transform):
    """CSS transform keyframes at small intervals; robust in standalone SVG images."""
    css = f".{name}{{animation:{name} {duration}s linear infinite}}@keyframes {name}{{"
    for i in range(samples + 1):
        css += f"{i*100/samples:.4f}%{{transform:{transform(i/samples)}}}"
    return css + "}"


def orbit(rx, ry, phase, t):
    # Rotate all ellipses by the same mild inclination, maintaining concentric rings.
    u = math.tau*(t + phase)
    th = math.radians(-12)
    x, y = rx*math.cos(u), ry*math.sin(u)
    return x*math.cos(th)-y*math.sin(th), x*math.sin(th)+y*math.cos(th)


def render_planets(repos, languages, end_day):
    ranked = sorted(languages.items(), key=lambda kv: (-kv[1],kv[0]))
    grand = sum(languages.values())
    top = ranked[:4]
    rem = grand - sum(n for _,n in top)
    if rem > 0:
        top.append(("Other", rem))
    palette = {
        'JavaScript':('#fff0ad','#e1a545','#79512b'),
        'TypeScript':('#b4e5ff','#4e9ac3','#245073'),
        'HTML':('#ffd1ae','#d37c65','#714336'),
        'CSS':('#e0efae','#89b473','#39644f'),
        'Python':('#ffe7a4','#cda070','#5f5144'),
        'Other':('#dce4ed','#8595ad','#46536b'),
    }
    alternates = [('#bae3d5','#6caea0','#2e5c59'),('#eedcae','#be905d','#6b513b')]
    colors = [palette.get(name,alternates[i%2]) for i,(name,_) in enumerate(top)]
    ellipses = [(62,30,.05,13),(108,44,.43,19),(158,58,.71,25),(206,73,.29,33),(256,88,.58,41)]
    cX,cY = 632,151
    css = '.twinkle{animation:stars 5.8s ease-in-out infinite}@keyframes stars{0%,100%{opacity:.28}50%{opacity:.85}}'
    css += '.sunbreath{animation:sun 7s ease-in-out infinite}@keyframes sun{0%,100%{opacity:.27}50%{opacity:.52}}'
    defs = gradient('sun',['#fff5cd','#f4b85c','#87472e'],True)
    defs += '<radialGradient id="sunhalo"><stop stop-color="#facb7c" stop-opacity=".44"/><stop offset="1" stop-color="#ef9556" stop-opacity="0"/></radialGradient>'
    for i, ((rx,ry,phase,duration),col) in enumerate(zip(ellipses,colors)):
        defs += gradient(f'planet{i}',col,True)
        sx,sy = orbit(rx,ry,phase,0)
        def transform(t,rx=rx,ry=ry,phase=phase,sx=sx,sy=sy):
            x,y = orbit(rx,ry,phase,t)
            return f'translate({x-sx:.3f}px,{y-sy:.3f}px)'
        css += motion_rule(f'orb{i}',duration,64,transform)
    detail = ', '.join(f'{name}: {n:,}' for name,n in ranked)
    s = start(310,'Language Orbit',f'Smoothly orbiting planets represent GitHub Linguist bytes across {len(repos)} original public code repositories, excluding this profile repository. {detail}. The legend is stationary for readability.',['#101b26','#080f18'],defs,css)
    heading(s,'02','GITHUB CODE MIX','Language Orbit','#9bc9e2')
    s.append(txt(31,91,f'{len(repos)} original public code repos',14,'#dde6ee',500))
    s.append(txt(31,113,'GitHub Linguist bytes · profile repo excluded',11,'#afbfcc'))
    s.append(line(31,132,259,132,'#354854'))
    for i,(name,n) in enumerate(top):
        y = 155 + 24*i
        s.append(circ(37,y-4,4.5,colors[i][0]))
        s.append(txt(51,y,name,14,'#e3edf2',600))
        s.append(mono(260,y,f'{100*n/grand:.1f}%',12,'#c9dbe4',650,'text-anchor="end"'))
    s.append(mono(31,287,'PUBLIC SNAPSHOT / '+end_day,9,'#9cadbf'))
    r = random.Random(10396)
    for j in range(192):
        x,y = r.randrange(302,939),r.randrange(18,292)
        s.append(circ(x,y,r.choice([.44,.58,.78,.95,1.14]),r.choice(['#779faf','#a6bed1','#526f8e']),
                      f'opacity="{r.uniform(.28,.68):.2f}"'+(f' class="twinkle" style="animation-delay:-{r.random()*6:.2f}s"' if j%7==0 else '')))
    for i,(rx,ry,_,_) in enumerate(ellipses[:len(top)]):
        s.append(f'<ellipse cx="{cX}" cy="{cY}" rx="{rx}" ry="{ry}" transform="rotate(-12 {cX} {cY})" fill="none" stroke="#94abbc" stroke-opacity="{.44-i*.036:.2f}" stroke-width=".7" stroke-dasharray="2 4"/>')
    s.append(circ(cX,cY,68,'url(#sunhalo)','class="sunbreath"'))
    s.append(circ(cX,cY,38,'url(#sunhalo)'))
    s.append(circ(cX,cY,21,'url(#sun)'))
    s.append(circ(cX-6,cY-7,4.4,'#fff7d4','opacity=".38"'))
    for i,((name,n),(rx,ry,phase,_)) in enumerate(zip(top,ellipses)):
        r0=[15.4,13.4,11.5,10.2,8.8][i]
        x,y=orbit(rx,ry,phase,0)
        col=colors[i]
        s.append(f'<g transform="translate({cX+x:.3f},{cY+y:.3f})"><g class="orb{i}"><title>{esc(name)}: {n:,} bytes</title>')
        s.append(circ(0,0,r0+3.6,col[1],'opacity=".23"'))
        s.append(circ(0,0,r0,f'url(#planet{i})'))
        if i==1 or i==3:
            s.append(f'<ellipse rx="{r0+6.4:.2f}" ry="{r0*.36:.2f}" transform="rotate(-26)" fill="none" stroke="{col[0]}" stroke-opacity=".79" stroke-width="1.05"/>')
        else:
            s.append(f'<path d="M{-r0*.85:.2f} {-r0*.37:.2f} Q0 {r0*.08:.2f} {r0*.88:.2f} {-r0*.31:.2f} M{-r0*.93:.2f} {r0*.19:.2f} Q0 {r0*.57:.2f} {r0*.82:.2f} {r0*.28:.2f}" fill="none" stroke="{col[0]}" stroke-opacity=".37" stroke-width="1.3" stroke-linecap="round"/>')
        s.append(circ(-r0*.31,-r0*.35,r0*.21,'#fff','opacity=".30"'))
        s.append('</g></g>')
    return end(s)


def swim(i,t):
    # Smooth loop with two harmonics. Each independent fish crosses the tank,
    # dives and resurfaces, rather than oscillating around a stationary panel.
    phases=(.5912,.1432,.0386,.2343,.9545,.0932)  # spread initial positions and reduce close passes
    signs=(1,-1,1,-1,-1,1)
    hph=(.2,1.9,.6,2.3,.8,-.7)
    vph=(.5,2.1,2.8,-.8,1.7,3.5)
    u=math.tau*(t*signs[i]+phases[i])
    x=480+(353+(i%3)*12)*math.sin(u)+(30+i*2)*math.sin(2*u+hph[i])
    y=161+(47+i%3*8)*math.sin(u+vph[i])+(18+i%2*8)*math.sin(2*u-hph[i])
    dx=signs[i]*((353+(i%3)*12)*math.cos(u)+2*(30+i*2)*math.cos(2*u+hph[i]))
    dy=signs[i]*((47+i%3*8)*math.cos(u+vph[i])+2*(18+i%2*8)*math.cos(2*u-hph[i]))
    # Foreshorten as they turn, then swap heading; body goes edge-on in the turn.
    flip=math.tanh(dx/45)
    pitch=math.degrees(math.atan2(dy,max(abs(dx),55)))
    pitch=max(-37,min(37,pitch)) * (1 if dx >= 0 else -1)
    depth=.87+.17*math.sin(u+vph[i]*.74)+i*.022
    return x,y,flip,pitch,depth


# Curated starter set resolved against the live public repository list every run.
# Non-fork replacements must have code and a human-readable description.
SCHOOL_PROJECTS = {
    "basin-crm": "Basin CRM",
    "video-calling": "Video Calling",
    "pawsaath-app": "Paw Saath App",
    "inventory_management": "Inventory Management",
    "spotify": "Spotify Library",
    "banking-system": "Banking System",
    "blog": "Blog",
    "mern-image-app": "MERN Image App",
}
SCHOOL_DURATIONS = (15, 18, 22, 17, 23, 20, 24, 19)


def secondary_repos(pins, repos, limit=8):
    excluded = {name.casefold() for name in pins}
    def eligible(r):
        return (not r.get("fork") and r.get("private") is False
                and r.get("visibility","public") == "public" and r.get("language")
                and r.get("name","").casefold() != OWNER.casefold()
                and r.get("full_name","").casefold() not in excluded)
    verified = {r["name"].casefold(): r for r in repos if eligible(r)}
    selected = []
    for key, name in SCHOOL_PROJECTS.items():
        r = verified.pop(key, None)
        if r:
            selected.append((r["full_name"], name))
    for key,r in sorted(verified.items(), key=lambda x:(x[1].get("pushed_at") or "",x[0]), reverse=True):
        if len(selected) >= limit:
            break
        description = r.get("description") or ""
        if len(description.strip()) < 14 or re.search(r"test|example|template|autogenerated",key,re.I):
            continue
        name = re.sub(r"[-_]+"," ",r["name"]).strip()
        if not name or any(name.casefold()==title.casefold() for _,title in selected):
            continue
        selected.append((r["full_name"],name))
    return selected[:limit]


def swim_small(i,t):
    # Wide independent loops around the back of the tank, without bunching behind
    # the pinned fish. Each changes heading and foreshortens through each turn.
    phases = (.74,.32,.54,.11,.63,.37,.91,.15)
    directions = (1,1,-1,1,-1,1,-1,-1)
    lift = (.2,1.3,2.7,3.1,4.2,5.3,.64,1.87)
    speed = directions[i]
    u = math.tau * (speed*t+phases[i])
    span = 293+13*(i%4)
    ripple = 25+4*(i%3)
    x=479+span*math.sin(u)+ripple*math.sin(2*u+lift[i])
    y=155+42*math.sin(u+lift[i])+19*math.cos(3*u+lift[i]*.6)+(i%3-1)*17
    dx=speed*(span*math.cos(u)+2*ripple*math.cos(2*u+lift[i]))
    dy=speed*(42*math.cos(u+lift[i])-57*math.sin(3*u+lift[i]*.6))
    flip=math.tanh(dx/38)
    pitch=max(-33,min(33,math.degrees(math.atan2(dy,max(abs(dx),55))))) * (1 if dx >= 0 else -1)
    depth=.29+.04*math.sin(u+lift[i])+.016*(i%4)
    return x,y,flip,pitch,depth


def render_reef(pins,pin_source,public_repos):
    school = secondary_repos(pins, public_repos)
    panel_height = 394 if school else 334
    palette=[
        ('#edc788','#ab624e',0),('#a7dac2','#488582',1),('#b2d7f2','#577caa',2),
        ('#e3eeb1','#879957',1),('#ffd1a0','#bf8266',0),('#a4e2e7','#47818b',2),
    ]
    durations=(17,21,14,25,19,23)
    repo_records={r['full_name'].casefold():r for r in public_repos}
    fish=[]
    css='.tail{transform-origin:-27px 0px;animation:tail .72s ease-in-out infinite}.bubble{animation:bubble 7.6s linear infinite}.ray{animation:ray 12s ease-in-out infinite}.weed{transform-box:fill-box;transform-origin:bottom center;animation:weed 5.7s ease-in-out infinite}'
    css+='@keyframes tail{0%,100%{transform:scaleX(1) skewY(-5deg)}50%{transform:scaleX(.66) skewY(7deg)}}@keyframes bubble{0%{transform:translateY(12px);opacity:0}18%{opacity:.48}78%{opacity:.35}100%{transform:translateY(-137px);opacity:0}}@keyframes ray{0%,100%{opacity:.23}50%{opacity:.48}}@keyframes weed{0%,100%{transform:skewX(-4deg)}50%{transform:skewX(5deg)}}'
    for i,(full_name,(c,d,body_kind)) in enumerate(zip(pins,palette)):
        name=full_name.split('/')[-1]
        display, tag=SHORT_NAMES.get(name.casefold(),(name,repo_records.get(full_name.casefold(),{}).get('language') or 'GitHub repository'))
        fish.append((display,tag,c,d,body_kind))
        sx,sy,*_=swim(i,0)
        def move(t,i=i,sx=sx,sy=sy):
            x,y,*_=swim(i,t)
            return f'translate({x-sx:.3f}px,{y-sy:.3f}px)'
        def turn(t,i=i):
            _,_,flip,pitch,depth=swim(i,t)
            return f'rotate({pitch:.3f}deg) scale({flip*depth:.4f},{depth:.4f})'
        css += motion_rule(f'swim{i}',durations[i],72,move)
        css += motion_rule(f'turn{i}',durations[i],72,turn)
    for i, _ in enumerate(school):
        sx,sy,*_ = swim_small(i,0)
        def small_move(t,i=i,sx=sx,sy=sy):
            x,y,*_ = swim_small(i,t)
            return f'translate({x-sx:.3f}px,{y-sy:.3f}px)'
        def small_turn(t,i=i):
            _,_,flip,pitch,depth=swim_small(i,t)
            return f'rotate({pitch:.3f}deg) scale({flip*depth:.4f},{depth:.4f})'
        css += motion_rule(f'school{i}',SCHOOL_DURATIONS[i],60,small_move)
        css += motion_rule(f'flick{i}',SCHOOL_DURATIONS[i],60,small_turn)
    defs=gradient('sand',['#34565b','#1c383d'])
    defs+='<linearGradient id="beam" x1="0%" y1="0%" x2="0%" y2="100%"><stop stop-color="#80beac" stop-opacity=".33"/><stop offset="1" stop-color="#446b6b" stop-opacity="0"/></linearGradient>'
    defs+='<radialGradient id="surface"><stop stop-color="#77ada7" stop-opacity=".23"/><stop offset="1" stop-color="#123d4b" stop-opacity="0"/></radialGradient>'
    defs+='<clipPath id="tank"><rect x="3" y="75" width="954" height="198" rx="8"/></clipPath>'
    defs+=''.join(gradient(f'fish{i}',[c,d],True) for i,(_,_,c,d,_) in enumerate(fish))
    desc='Pinned projects are represented by large swimming fish: '+', '.join(n for n,_,_,_,_ in fish)+'. Other projects are small independently swimming fish: '+', '.join(n for _,n in school)+'. The matching legends are stationary for readability.'
    s=start(panel_height,'Repository Reef',desc,['#153747','#091d29'],defs,css)
    s.append('<ellipse cx="602" cy="5" rx="520" ry="115" fill="url(#surface)"/>')
    for i,(x,m) in enumerate([(78,206),(263,387),(489,620),(734,856),(886,990)]):
        s.append(poly([(x,-6),(x+45,-6),(m+46,255),(m-3,255)],'url(#beam)',f'class="ray" style="animation-delay:-{i*2.2}s"'))
    s.append('<path d="M0 247Q95 229 248 250T478 248T718 250T960 239V272H0Z" fill="#12343c" stroke="#2c5258" stroke-width="1"/>')
    s.append('<path d="M0 263Q122 241 251 260T496 264T747 255T960 263V280H0Z" fill="url(#sand)" stroke="#487070" stroke-opacity=".62" stroke-width="1"/>')
    rng=random.Random(7393)
    for _ in range(75):
        s.append(circ(rng.randrange(8,953),rng.randrange(261,279),rng.choice([.48,.68,.95]),'#a4c3b7','opacity=".33"'))
    def plants(rows):
        for i,(x,k) in enumerate(rows):
            s.append(f'<g transform="translate({x},263) scale({k})"><g class="weed" style="animation-delay:-{i*.71}s">')
            for j in range(5):
                xx=j*8-17; p=rng.randrange(11,36); hh=rng.randrange(43,98); mid=rng.uniform(-17,16)
                s.append(f'<path d="M{xx} 0 Q{xx+mid:.2f} {-hh*.34:.2f} {xx+6} {-hh*.61:.2f} T{xx-p//4} {-hh}" fill="none" stroke="{rng.choice(["#3b7369","#4b8275","#67988a","#497969"])}" stroke-width="{rng.uniform(1.7,3.8):.2f}" stroke-linecap="round" opacity=".82"/>')
            s.append('</g></g>')
    plants([(26,.67),(142,.41),(280,.63),(432,.46),(622,.55),(792,.61),(935,.77)])
    s.append('<g clip-path="url(#tank)">')
    for i in range(33):
        x=rng.randrange(26,934); y=rng.randrange(200,257); rr=rng.uniform(1.1,3.8)
        s.append(circ(x,y,rr,'none',f'stroke="#9dc6c4" stroke-width=".72" opacity=".3" class="bubble" style="animation-delay:-{(i*1.61)%7.6:.2f}s"'))
    # The school lives on the rear layer. Muted colors and smaller silhouettes
    # keep the large numbered pinned fish in the visual foreground.
    quiet_colors = [('#7caaa1','#35615e'),('#b6b78d','#697e64'),('#92aac2','#4f6f8b'),('#a3c8b9','#4c7970'),
                    ('#719791','#3d6e66'),('#c2aa85','#776d55'),('#82a6ab','#4d747b'),('#abaec4','#5e6687')]
    for i,(full_name,name) in enumerate(school):
        x,y,flip,pitch,depth=swim_small(i,0)
        fill,dark=quiet_colors[i]
        badge=chr(65+i)
        s.append(f'<g transform="translate({x:.3f},{y:.3f})"><g class="school{i}" opacity=".91"><title>{esc(name)} ({esc(full_name)})</title>')
        s.append(f'<g class="flick{i}" style="transform:rotate({pitch:.3f}deg) scale({flip*depth:.4f},{depth:.4f})">')
        s.append(f'<path d="M-27 0Q-43 -4 -55 -16L-48 0 -55 16Q-40 10 -27 0Z" fill="{dark}" stroke="{fill}" stroke-width="2.3" class="tail" style="animation-delay:-{i*.13}s"/>')
        s.append(f'<path d="M-32 0Q-12 -22 13 -15Q30 -12 35 0Q22 18 1 18Q-17 17 -32 0Z" fill="{fill}" stroke="{dark}" stroke-width="2.4"/>')
        s.append(f'<path d="M-16 -12Q-6 -25 10 -12M-17 0Q-6 -4 5 0M7 3Q-4 6 -8 10Q4 13 10 6" fill="none" stroke="{dark}" stroke-width="2.6" stroke-linecap="round"/>')
        s.append(circ(23,-3,3.8,'#e6efe8'))
        s.append(circ(24,-3,2.1,'#143038'))
        s.append('</g>')
        s.append(f'<rect x="-6.4" y="8.5" width="12.8" height="11.7" rx="4" fill="#122e38" stroke="{fill}" stroke-width=".55"/>')
        s.append(mono(0,17,badge,8.3,'#d7e7e7',700,'text-anchor="middle"'))
        s.append('</g></g>')
    for i,(name,tag,c,d,shape) in enumerate(fish):
        x,y,flip,pitch,depth=swim(i,0)
        s.append(f'<g transform="translate({x:.3f},{y:.3f})"><g class="swim{i}"><title>{esc(name)} — {esc(tag)}</title>')
        s.append(f'<g class="turn{i}" style="transform:rotate({pitch:.3f}deg) scale({flip*depth:.4f},{depth:.4f})">')
        if shape==0:
            tail='M-27 0Q-46 -5 -51 -20Q-51 -3 -47 0Q-51 4 -51 20Q-44 11 -27 0Z'
            body='M-32 0C-17 -21 14 -21 35 -3Q39 0 35 4C12 24 -18 20 -32 0Z'
        elif shape==1:
            tail='M-29 0Q-52 -6 -53 -15Q-60 -1 -51 13Q-47 7 -29 0Z'
            body='M-34 0C-25 -14 -9 -22 8 -20Q25 -15 36 1Q25 21 0 21Q-23 19 -34 0Z'
        else:
            tail='M-30 0Q-44 -5 -56 -14L-52 0 -56 15Q-40 9 -30 0Z'
            body='M-33 0C-17 -17 16 -17 36 -1C15 16 -18 17 -33 0Z'
        s.append(f'<path d="{tail}" fill="{d}" stroke="{c}" stroke-width="1.05" class="tail" style="animation-delay:-{i*.13}s"/>')
        s.append(f'<path d="M-20 -9Q-16 -25 5 -21Q7 -18 14 -10" fill="{d}" stroke="{c}" stroke-opacity=".55" stroke-width=".85"/>')
        s.append(f'<path d="{body}" fill="url(#fish{i})" stroke="{c}" stroke-width="1.15"/>')
        s.append(f'<path d="M-23 2Q-11 -8 11 -4M-20 6Q-11 11 6 8" fill="none" stroke="{c}" stroke-opacity=".46" stroke-width=".87"/>')
        for xx in [-16,-9,-2]:
            s.append(f'<path d="M{xx} -11Q{xx+6} -4 {xx+5} 5Q{xx+4} 8 {xx+3} 10" fill="none" stroke="{c}" stroke-opacity=".50" stroke-width=".7"/>')
        s.append(f'<path d="M7 4Q0 7 -6 13Q9 16 14 6" fill="{d}" opacity=".78"/>')
        s.append(circ(23,-3,4,'#f4e9cc'));s.append(circ(24,-3,2,'#10242b'))
        s.append(f'<path d="M15 -8Q12 -1 15 7M33 2L36 2" fill="none" stroke="{d}" stroke-width="1.1" opacity=".85"/>')
        s.append('</g>')
        s.append(f'<rect x="-9" y="15" width="18" height="14" rx="5" fill="#102b35" stroke="{c}" stroke-width=".5" opacity=".9"/>')
        s.append(mono(0,25,str(i+1),8.2,c,700,'text-anchor="middle"'))
        s.append('</g></g>')
    s.append('</g>')
    plants([(66,.39),(357,.43),(554,.36),(851,.49)])
    s.append(f'<path d="M0 278H960V{panel_height}H0Z" fill="#0e2832" stroke="#527276" stroke-width=".7"/>')
    heading(s,'03','PINNED REPOSITORIES' if pin_source=='public pins' else 'RECENT REPOSITORIES','Repository Reef','#a6dfd2')
    s.append(mono(931,46,f'{len(fish)+len(school):02d} / SWIMMING PROJECTS',10,'#b2cecf',600,'text-anchor="end"'))
    for i,(name,tag,c,d,_) in enumerate(fish):
        x=30+i*154
        s.append(circ(x+7,302,7.3,c))
        s.append(mono(x+7,305,str(i+1),8.2,'#12272e',700,'text-anchor="middle"'))
        shown=name if len(name)<=19 else name[:18]+'…'
        s.append(txt(x+19,306,shown,min(13.2,128/max(1,len(shown)*.57)),'#f1f5f6',680))
        s.append(txt(x+19,322,tag,9.2,'#b0c8cf',500))
    if school:
        s.append(line(29,332,931,332,'#36545b',.8))
        s.append(mono(31,350,'SMALL FISH / MORE PUBLIC PROJECTS',9.2,'#9cc7bb',700))
        for i,(_,name) in enumerate(school):
            x=31+(i%4)*231
            y=368+(i//4)*16
            fill,_=quiet_colors[i]
            s.append(circ(x+5,y-3.6,5.5,fill))
            s.append(mono(x+5,y-1.2,chr(65+i),6.5,'#14292f',800,'text-anchor="middle"'))
            shown=name if len(name)<=28 else name[:27]+'…'
            s.append(txt(x+15,y,shown,10.8,'#c8d9db',540))
    return end(s)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--fixtures", type=Path, help="Offline test snapshots directory")
    args = parser.parse_args()
    try:
        days, public_repos, pins, pin_source, original, languages = read_sources(args.fixtures)
        start, stop = days[0][0], days[-1][0]
        provenance = {
            "calendar": {
                "source": f"{GITHUB}/users/{OWNER}/contributions",
                "counts": "GitHub public contribution calendar tooltips grouped by data-date",
                "span": [start,stop],
                "total": sum(x[3] for x in days),
                "active_days": sum(x[3]>0 for x in days),
                "peak_daily": max(x[3] for x in days),
                "calendar_cells": len(days),
            },
            "languages": {
                "source": f"{API}/users/{OWNER}/repos?per_page=100&type=owner",
                "per_repository_source": f"{API}/repos/{OWNER}/{{repo}}/languages",
                "scope": "Original public code repos with a detected primary language, excluding this profile repository. No private code or forks included.",
                "measure": "GitHub Linguist code bytes",
                "repository_count": len(original),
                "figures": dict(sorted(languages.items(), key=lambda kv: (-kv[1], kv[0]))),
            },
            "aquarium": {
                "source": f"{GITHUB}/{OWNER}",
                "selection": pin_source,
                "repositories": pins,
                "small_fish": [full_name for full_name,_ in secondary_repos(pins, public_repos)],
            },
        }
        outputs = {
            "city.svg": render_city(days),
            "language-orbit.svg": render_planets(original, languages, stop),
            "repository-reef-v3.svg": render_reef(pins, pin_source, public_repos),
            "world-data-provenance.json": json.dumps(provenance, indent=2) + "\n",
        }
        changed = save_if_changed(args.output_dir, outputs)
        print("Updated: " + ", ".join(changed) if changed else "No data changes.")
    except (InvalidSource, OSError, ValueError, KeyError, ElementTree.ParseError) as error:
        print(f"Refresh aborted: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
