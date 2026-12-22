#!/usr/bin/env python3
"""Refresh original profile visuals from verified public GitHub data (stdlib only)."""

import argparse
import collections
import concurrent.futures
import datetime
import html
from html.parser import HTMLParser
import json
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


def render_planets(repos,languages,end_day):
    mode='GitHub Linguist code bytes'
    foot='GitHub Linguist bytes · profile repo excluded'
    pct=True
    grand=sum(languages.values())
    colors={'JavaScript':('#fde194','#d2973c','#584027'),'TypeScript':('#9ee0fa','#4d9dcc','#194762'),'HTML':('#f5bd9c','#d8795f','#6f3c33'),'CSS':('#d7efc5','#84ad7e','#305347'),'Python':('#ffe8a1','#ca9a5c','#573d2b'),'Shell':('#d4e3eb','#7a9daa','#283c47'),'Other':('#dce3ee','#8592a7','#313c52')}
    top=sorted(languages.items(), key=lambda kv: (-kv[1], kv[0]))[:4]
    if len(languages)>4: top=top+[('Other',grand-sum(v for _,v in top))]
    css='.pulse{animation:pulse 5.8s ease-in-out infinite}.twinkle{animation:twinkle 4.6s ease-in-out infinite}.sat{animation:orbit 14s linear infinite;transform-origin:0 0}@keyframes pulse{0%,100%{opacity:.28}50%{opacity:.65}}@keyframes twinkle{0%,100%{opacity:.25}50%{opacity:1}}@keyframes orbit{to{transform:rotate(360deg)}}'
    defs=gradient('core',['#fff1c1','#e69e52','#98592e'],True)
    defs+=''.join(gradient('p'+str(i), list(colors.get(name,colors['Other'])),True) for i,(name,_) in enumerate(top))
    s=start(292,'Language Orbit',f'{mode} across {len(repos)} original public code repositories on GitHub, excluding this profile repository: '+', '.join(f'{k}: {v:,}' for k,v in sorted(languages.items(), key=lambda kv: (-kv[1], kv[0])))+'. The diagram is stylized, and not a model of orbital distance.',['#111b29','#070d15'],defs,css)
    heading(s,'02','CODE MIX','Language Orbit','#9bc9e2')
    s.append(txt(31,91,f'{len(repos)} original public code repos',14,'#d4dfe6',500))
    s.append(txt(31,112,foot,11,'#9faebb'))
    for i,(name,n) in enumerate(top):
        yy=148+i*23
        s.append(circ(36,yy-4,4,colors.get(name,colors['Other'])[0]))
        s.append(txt(49,yy,name,13,'#dce7eb',550))
        s.append(mono(255,yy, f'{100*n/grand:.1f}%' if pct else f'{n} repos',11,'#c6d7df',600,'text-anchor="end"'))
    s.append(mono(31,272,'SNAPSHOT / '+end_day,9,'#94acbb'))
    r=random.Random(9396)
    for i in range(160):
        x,y=r.randrange(306,934),r.randrange(24,274)
        rad=r.choice([.5,.6,.75,.85,1.15])
        s.append(circ(x,y,rad,r.choice(['#52767d','#b8c6d9','#65869c']),f'opacity="{r.uniform(.25,.60):.2f}"'+(f' class="twinkle" style="animation-delay:-{r.random()*5:.2f}s"' if i%7==0 else '')))
    for i,(rx,ry) in enumerate([(66,27),(111,43),(157,59),(205,72),(253,91)][:len(top)]):
        s.append(f'<ellipse cx="639" cy="145" rx="{rx}" ry="{ry}" transform="rotate(-17 639 145)" fill="none" stroke="#6b8799" stroke-opacity="{.62-i*.07:.2f}" stroke-width=".7" stroke-dasharray="{2+i%2} 4"/>')
    s.append(circ(639,145,40,'#d99e57','opacity=".19" class="pulse"'))
    s.append(circ(639,145,33,'#eeb85d','opacity=".19"'))
    s.append(circ(639,145,26,'url(#core)'))
    s.append(mono(639,149,'AP',12,'#362112',700,'text-anchor="middle"'))
    coords=[(696,114,22),(542,184,20),(477,130,16),(819,157,15),(854,65,11)]
    for i,((name,n),(x,y,radius)) in enumerate(zip(top,coords)):
        col=colors.get(name,colors['Other'])
        s.append(f'<g><title>{esc(name)}: {n:,} {"bytes" if pct else "repositories"}</title>')
        s.append(circ(x,y,radius+6,col[1],f'class="pulse" style="animation-delay:-{i*.74}s"'))
        s.append(circ(x,y,radius,'url(#p'+str(i)+')'))
        s.append(f'<ellipse cx="{x}" cy="{y}" rx="{radius+7}" ry="{radius*.38}" transform="rotate(-23 {x} {y})" fill="none" stroke="{col[0]}" stroke-opacity=".64" stroke-width="1.1"/>')
        s.append(circ(x-radius*.31,y-radius*.33,radius*.22,'#ffffff','opacity=".14"'))
        s.append(mono(x,y+radius+17,name.upper(),9,col[0],600,'text-anchor="middle"'))
        s.append('</g>')
    return end(s)


def render_reef(pins,pin_source,public_repos):
    templates = [
        ('#edbc79','#a55f48',394,108,1.1,0),
        ('#8bcab4','#316e70',583,103,.93,1),
        ('#a6cfee','#426da5',793,97,1.0,2),
        ('#dbe7a9','#73935b',440,190,.91,1),
        ('#e3a47f','#935f54',634,190,1.04,0),
        ('#98d9d6','#3b818d',826,189,.88,2),
    ]
    repo_records = {r["full_name"].casefold(): r for r in public_repos}
    fish = []
    for full_name, (c, d, x, y, scale, style) in zip(pins, templates):
        name = full_name.split("/")[-1]
        rec = repo_records.get(full_name.casefold(), {})
        display, tag = SHORT_NAMES.get(name.casefold(), (name, rec.get("language") or "GitHub repository"))
        fish.append((display,c,d,tag,x,y,scale,style))
    css='.drift{animation:swim 8s ease-in-out infinite}.tail{transform-origin:-27px 0px;animation:tail 1.15s ease-in-out infinite}.bubble{animation:rise 7s linear infinite}.ray{animation:ray 11s ease-in-out infinite}.weed{transform-box:fill-box;transform-origin:bottom center;animation:weed 5.6s ease-in-out infinite}@keyframes swim{0%,100%{transform:translate(0,0)}35%{transform:translate(12px,-5px)}70%{transform:translate(-10px,4px)}}@keyframes tail{0%,100%{transform:scaleX(1)}50%{transform:scaleX(.69)}}@keyframes rise{0%{transform:translateY(11px);opacity:0}17%{opacity:.6}80%{opacity:.42}100%{transform:translateY(-105px);opacity:0}}@keyframes ray{0%,100%{opacity:.27}50%{opacity:.60}}@keyframes weed{0%,100%{transform:skewX(-3deg)}50%{transform:skewX(4deg)}}'
    defs=gradient('sand',['#1d3d44','#162329'])+gradient('ray',['#467367','#1d383f','#112535'])
    defs+=''.join(gradient('f'+str(i),[c,d],True) for i,(_,c,d,*_) in enumerate(fish))
    s=start(280,'Repository Reef','Pinned GitHub projects represented by fish: '+', '.join(x[0] for x in fish)+'.',['#12303b','#081921'],defs,css)
    for i,(a,b) in enumerate([(273,405),(454,598),(697,812),(855,923)]):
        s.append(poly([(a,-6),(a+44,-6),(b+46,248),(b,248)],'url(#ray)',f'class="ray" style="animation-delay:-{i*2.3}s"'))
    s.append('<path d="M0 249Q111 228 261 251T543 250T783 247T960 245V280H0Z" fill="url(#sand)" stroke="#365b5f" stroke-width="1"/>')
    r=random.Random(93)
    for i in range(62):
        s.append(circ(r.randrange(8,953),r.randrange(256,278),r.choice([.5,.8,1]),'#97b3ab','opacity=".33"'))
    for i,(x,k) in enumerate([(26,.44),(209,.58),(303,.69),(348,.43),(501,.46),(547,.32),(711,.49),(756,.30),(934,.73)]):
        s.append(f'<g transform="translate({x},252) scale({k})"><g class="weed" style="animation-delay:-{i*.49}s">')
        for j in range(5):
            startx=j*8-18; p=r.randrange(10,40); h=r.randrange(44,93); mid=r.uniform(-17,16)
            s.append(f'<path d="M{startx} 0 Q{startx+mid} {-h*.34} {startx+6} {-h*.61} T{startx-p//4} {-h}" fill="none" stroke="{r.choice(["#477f70","#528b78","#629785","#3f776f"])}" stroke-width="{r.uniform(1.8,3.9):.2f}" stroke-linecap="round" opacity=".9"/>')
        s.append('</g></g>')
    for i in range(27):
        x=r.randrange(285,952);y=r.randrange(192,256); rad=r.uniform(1.2,4.2)
        s.append(circ(x,y,rad,'none',f'stroke="#80b5b4" stroke-width=".7" opacity=".35" class="bubble" style="animation-delay:-{(i*1.61)%7:.2f}s"'))
    heading(s,'03','PINNED REPOSITORIES' if pin_source == 'public pins' else 'RECENT REPOSITORIES','Repository Reef','#9cd5c7')
    s.append(txt(31,92,f'{len(fish)} '+('project' if len(fish) == 1 else 'projects')+', one little ecosystem.',14,'#d3e2e7'))
    s.append(mono(31,269,'GITHUB / ARYAN1396',9,'#aec8cf'))
    for i,(name,col,dark,tag,x,y,k,style) in enumerate(fish):
        s.append(f'<g transform="translate({x},{y})"><g class="drift" style="animation-delay:-{i*1.23}s">')
        s.append(f'<g transform="scale({k})"><title>{esc(name)} — {esc(tag)}</title>')
        if style==0:
            tail='M-27 0 Q-46 -5 -51 -20 Q-51 -3 -47 0 Q-51 4 -51 20 Q-44 11 -27 0Z'
            body='M-32 0 C-17 -21 14 -21 35 -3 Q39 0 35 4 C12 24 -18 20 -32 0Z'
        elif style==1:
            tail='M-29 0 Q-52 -6 -53 -15 Q-60 -1 -51 13 Q-47 7 -29 0Z'
            body='M-34 0 C-25 -14 -9 -22 8 -20 Q25 -15 36 1 Q25 21 0 21 Q-23 19 -34 0Z'
        else:
            tail='M-30 0 Q-44 -5 -56 -14 L-52 0 -56 15 Q-40 9 -30 0Z'
            body='M-33 0 C-17 -17 16 -17 36 -1 C15 16 -18 17 -33 0Z'
        s.append(f'<path d="{tail}" fill="{dark}" stroke="{col}" stroke-width="1" class="tail" style="animation-delay:-{i*.19}s"/>')
        s.append(f'<path d="M-20 -9 Q-16 -25 5 -21 Q7 -18 14 -10" fill="{dark}" stroke="{col}" stroke-opacity=".52" stroke-width=".8"/>')
        s.append(f'<path d="{body}" fill="url(#f{i})" stroke="{col}" stroke-width="1.1"/>')
        for xx in [-17,-9,-1]:
            s.append(f'<path d="M{xx} -11 Q{xx+6} -4 {xx+5} 5 Q{xx+4} 8 {xx+3} 10" fill="none" stroke="{col}" stroke-opacity=".45" stroke-width=".7"/>')
        s.append(f'<path d="M7 4 Q0 7 -6 13 Q9 16 14 6" fill="{dark}" opacity=".78"/>')
        s.append(circ(23,-3,4,'#f4e9cc'));s.append(circ(24,-3,2,'#10242b'))
        s.append(f'<path d="M15 -8 Q12 -1 15 7 M33 2 L36 2" fill="none" stroke="{dark}" stroke-width="1.1" opacity=".85"/>')
        s.append('</g></g>')
        shown = name if len(name) <= 24 else name[:23]+'…'
        s.append(txt(0,34,shown,min(14,165/(max(1,len(shown))*.56)),'#f2f6f5',650,'text-anchor="middle"'))
        s.append(txt(0,49,tag,10,'#bdd6db',450,'text-anchor="middle"'))
        s.append('</g>')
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
            },
        }
        outputs = {
            "city.svg": render_city(days),
            "planets.svg": render_planets(original, languages, stop),
            "aquarium.svg": render_reef(pins, pin_source, public_repos),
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
