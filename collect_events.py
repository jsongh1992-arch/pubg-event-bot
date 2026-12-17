"""PUBG public-event notifications. No credentials in files; run via GitHub Actions."""
import argparse
import concurrent.futures
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import urljoin, urlsplit, parse_qs
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from lxml import html

STEAM = "https://pubg.com/ko/events/notice?category=event&period=PROGRESS&label=label_pc"
KBOARD = "https://bbs-pubg.kakaogames.com/gaia/do/pubg/gm/list?bbsId=PN002&objCate1=254"
KLIST = "https://pubg.kakaogames.com/pubg/event/progress/index"
STATE = Path("sent-events.json")
KST = dt.timezone(dt.timedelta(hours=9))
UA = "PUBG-Event-Notifier/1.0 (public event listings)"
COLORS = {"STEAM": 0x66C0F4, "KAKAO": 0xFEE500}
BLOCKED = re.compile(r"패치\s*노트|점검\s*(?:안내|연장|일정)|핫픽스|알려진\s*문제|불법\s*프로그램|확률형\s*아이템|당첨자\s*발표|\[종료\]|\[마감\]|상점\s*안내|구매\s*이벤트|팝업\s*스토어|부스\s*안내|후기\s*이벤트", re.I)
GAME = re.compile(r"특별\s*보급|check.?in|출석|접속|미션|핫타임|플레이|게임\s*내|인게임|special drops|보급|포인트샵", re.I)
REWARD = re.compile(r"무료|보상|쿠폰|리딤|경품|드롭스|드랍스|지급|g.coin|헌터\s*상자|교환|추첨|보급|reward", re.I)
WEB = re.compile(r"웹\s*이벤트|web event|이벤트\s*페이지|포인트샵|온라인\s*이벤트", re.I)

def clean(s):
    return " ".join((s or "").split())

def txt(n):
    return clean(n.text_content())

def classpath(c):
    return "contains(concat(' ',normalize-space(@class),' '),' " + c + " ')"

def get(url):
    req = Request(url, headers={"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"})
    with urlopen(req, timeout=30) as r:
        data = r.read(4_000_001)
        if len(data) > 4_000_000:
            raise ValueError("Response exceeds size limit")
        return html.fromstring(data.decode("utf-8", errors="replace"))

def trusted(url):
    p = urlsplit(url)
    h = p.hostname or ""
    return p.scheme == "https" and (h == "pubg.com" or h.endswith(".pubg.com") or h == "kakaogames.com" or h.endswith(".kakaogames.com") or h.endswith(".krafton.com") or h.endswith(".kakaocdn.net") or h.endswith(".daumcdn.net"))

def image_of(node, base):
    for n in node.xpath(".//img"):
        u = urljoin(base, n.get("data-src") or n.get("src") or "")
        if trusted(u) and urlsplit(u).path != "/" and n.get("src"):
            return u
    return ""

# Participation destinations must come from an official source's actual links.
# Do not infer URLs or treat the news article itself as the participation page.
def participation_url(url):
    try:
        if not isinstance(url,str) or len(url)>850 or re.search(r"[\s()<>]",url):
            return False
        parts=urlsplit(url)
        host=parts.hostname or ""
        if parts.scheme!="https" or parts.username or parts.password or parts.port not in (None,443):
            return False
        if not any(host==domain or host.endswith("."+domain)
                   for domain in ("pubg.com","kakaogames.com","krafton.com")):
            return False
        path=parts.path.lower().rstrip("/")
        if re.search(r"/(?:news|notice|gaia|support|help|login|signin|terms|privacy|redeem)(?:/|$)",path):
            return False
        return bool(path and path!="/" and (re.search(r"/(?:events?|promotions?|campaigns?|web[-_]?event)(?:/|$)",path)
                    or host.startswith(("event.","events.","promotion."))))
    except (ValueError,TypeError):
        return False

def participation_candidates(node,base):
    results=[]
    for a in node.xpath("self::a[@href] | .//a[@href]"):
        if a.xpath("ancestor::s | ancestor::strike | ancestor::del"):
            continue
        label=clean(txt(a)+" "+(a.get("aria-label") or "")+" "+(a.get("title") or ""))
        if not re.search(r"(?:이벤트\s*(?:페이지|참여|접속|바로\s*가기)|웹\s*이벤트|참여하기|참여\s*바로가기|event\s*(?:page|participation)|join\s*(?:the\s*)?event)",label,re.I):
            continue
        if re.search(r"유의\s*사항|규정|당첨자|공지|종료|결과|콘솔\s*전용",label,re.I):
            continue
        url=urljoin(base,a.get("href",""))
        if participation_url(url):
            results.append((label,url))
    return results

def choose_participation(candidates,platform,article_url):
    """Prefer matching platform-specific labels; don't guess between two links."""
    chosen=[]
    for label,url in candidates:
        if url==article_url: continue
        if platform=="STEAM" and re.search(r"카카오|카배|kakao|콘솔|console",label,re.I) and not re.search(r"공통|스팀|steam|PC",label,re.I):
            continue
        if platform=="KAKAO" and re.search(r"스팀|steam|콘솔|console",label,re.I) and not re.search(r"공통|카카오|카배|kakao|PC",label,re.I):
            continue
        specific=bool(re.search(r"스팀|steam" if platform=="STEAM" else r"카카오|카배|kakao",label,re.I))
        chosen.append((specific,url))
    # Prefer the platform-specific choice when both generic and specific links are present.
    if any(specific for specific,_ in chosen):
        chosen=[(specific,url) for specific,url in chosen if specific]
    urls=list(dict.fromkeys(url for _,url in chosen))
    return urls[0] if len(urls)==1 else ""

def category(title, body):
    if re.search(r"리딤\s*코드|쿠폰\s*코드|쿠폰\s*등록|redeem code", title+" "+body, re.I):
        return "🎟️ 쿠폰"
    if WEB.search(title):
        return "🌐 웹이벤트"
    if GAME.search(title) or re.search(r"미션|로비|게임\s*접속|플레이", body):
        return "🎮 게임 내 이벤트"
    if REWARD.search(title+" "+body):
        return "🎁 무료 보상·경품"
    if WEB.search(body):
        return "🌐 웹이벤트"
    return ""

def title_clean(s):
    return clean(re.sub(r"^\[(?:수정|재안내|안내|추가)\]\s*", "", s))

def lines(node):
    """Visible text with line breaks preserved, ignoring struck-out text."""
    result = []
    def walk(n):
        if n.tag in ("script", "style", "s", "strike", "del"):
            return
        if n.tag == "br":
            result.append("\n")
            return
        if n.tag in ("p", "li", "tr", "h2", "h3", "h4", "div"):
            result.append("\n")
        if n.text:
            result.append(n.text)
        for ch in n:
            walk(ch)
            if ch.tail:
                result.append(ch.tail)
        if n.tag in ("p", "li", "tr", "h2", "h3", "h4", "div"):
            result.append("\n")
    walk(node)
    return [clean(s) for s in "".join(result).splitlines() if clean(s)]

DATE = re.compile(r"(?<!\d)(20\d{2}|\d{2})\s*(?:년\s*|[./-])\s*(\d{1,2})\s*(?:월\s*|[./-])\s*(\d{1,2})(?:일)?(?:\s*\([^)]{1,5}\))?(?:\s*,?\s*(\d{1,2}):(\d{2}))?")
def date_values(s):
    vals=[]
    for m in DATE.finditer(s):
        y,mo,d,h,mi=m.groups()
        try:
            vals.append((dt.datetime(int(y)+(2000 if len(y)==2 else 0),int(mo),int(d),int(h or 0),int(mi or 0),tzinfo=KST), bool(h)))
        except ValueError:
            pass
    return vals

def period_end(period):
    """Only a single, complete, unambiguous date range may trigger deletion."""
    if not period or re.search(r"별도 안내|추후 안내|미정|무기한|상시|변경 가능", period):
        return None
    vals=date_values(period)
    if len(vals)!=2 or not re.search(r"~| - |–|부터",period):
        return None
    if "UTC" in period.upper() and "KST" in period.upper():
        return None
    start=vals[0][0]
    end,timed=vals[1]
    if not timed: end+=dt.timedelta(days=1)
    if end<=start: return None
    if "UTC" in period.upper(): end+=dt.timedelta(hours=9)
    return end

def expired(period):
    end=period_end(period)
    return end is not None and end <= dt.datetime.now(KST)

def fields(ls):
    """Extract labeled sections; prefer PC dates over console dates."""
    groups = {"period":[], "reward":[], "how":[], "code":[]}
    mode = ""
    console = False
    for line in ls:
        s = re.sub(r"^[◇◆■▶]\s*", "", line).strip()
        if re.fullmatch(r"(?:총\s*)?(?:획득\s*(?:가능한?|가능)\s*)?보상(?:\s*안내)?\s*[:：]?", s):
            mode="reward"; continue
        if re.fullmatch(r"(?:이벤트|참여|진행)\s*기간\s*[:：]?",s):
            mode="period"; continue
        if re.fullmatch(r"(?:이벤트\s*)?(?:참여\s*방법|미션)\s*[:：]?",s):
            mode="how"; continue
        if re.fullmatch(r"(?:유의\s*사항|주의\s*사항|참고|당첨자\s*발표)\s*[:：]?",s):
            mode=""; continue
        if re.match(r"^(?:console|콘솔)\s*:",s,re.I):
            console=True; continue
        if re.match(r"^PC(?:\s*&\s*Console)?\s*:",s,re.I):
            console=False
            if date_values(s): groups["period"].append(s)
            continue
        if console: console=False
        if re.match(r"^(?:쿠폰|리딤)\s*코드\s*[:：]",s):
            groups["code"].append(s); continue
        if mode and len(s)<1400:
            groups[mode].append(s)
    # Keep dates with a date range and avoid unrelated policy/reward reset dates.
    periods = [x for x in groups["period"] if len(date_values(x))>=2 and re.search(r"~| - |–|부터",x)]
    if not periods:
        periods = [x for x in ls if len(date_values(x))>=2 and re.search(r"~| - |–|부터",x) and not re.match(r"^(?:console|콘솔)\s*:",x,re.I)]
    def join(a, n=7):
        return "\n".join(dict.fromkeys(a[:n]))[:950]
    return {"period":join(periods,1),"reward":join(groups["reward"],10),"how":join(groups["how"],8),"code":join(groups["code"],4)}

def make(platform,title,url,source_id,ls=(),image="",fallback_period="",summary="",candidates=(),direct=""):
    title=title_clean(title)
    if not title or BLOCKED.search(title): return None
    ls=list(ls)
    body=" ".join(ls)
    typ=category(title,body+" "+summary)
    if not typ: return None
    f=fields(ls)
    if not f["period"]: f["period"]=fallback_period
    if f["period"] and expired(f["period"]): return None
    # A web-event period may be nested in the participation section.
    if not f["how"]:
        steps=[x for x in ls if re.search(r"로그인하여|로비 배너|참여하기.{0,15}클릭|접속하여|인증해주세요|이벤트 페이지에 진입",x) and not re.search(r"초기화|유의 사항",x)]
        f["how"]="\n".join(steps[:5])[:950]
    # Dates without a complete visible range are not invented.
    if not f["how"] and summary: f["how"]=summary[:450]
    if not f["reward"] and summary and REWARD.search(summary): f["reward"]=summary[:450]
    event_link=""
    if typ=="🌐 웹이벤트" or WEB.search(title):
        if direct and participation_url(direct):
            event_link=direct
        else:
            event_link=choose_participation(candidates,platform,url)
    return dict(platform=platform,title=title,url=url,id=source_id,category=typ,image=image,event_link=event_link,**f)

def steam_sections(body,base=STEAM):
    current=None
    out=[]
    def flush():
        if current and current[1]:
            out.append(current)
    for n in body:
        if n.tag in ("h2","h3"):
            h=txt(n)
            # H3 headings can be labels; don't split a mission/reward/period label.
            if h and not re.search(r"^(?:미션|참여 방법|(?:총 )?획득 가능(?:한)? 보상|이벤트 기간|유의 사항)$",h):
                flush()
                current=[h,[],image_of(n,STEAM),participation_candidates(n,base)]
                continue
        if current:
            current[1].extend(lines(n))
            current[3].extend(participation_candidates(n,base))
            if not current[2]: current[2]=image_of(n,STEAM)
    flush()
    return out

def parse_steam(index, fetch):
    # PUBG uses Nuxt cards without href. Match postId with the corresponding title
    # from the serialized public page state, without executing any JavaScript.
    lookup={}
    for script in index.xpath("//script"):
        raw=script.text or ""
        for m in re.finditer(r'identifier:"events",postId:(\d+),(.{0,3500}?)title:("(?:\\.|[^"\\])*")',raw,re.S):
            try: lookup[clean(json.loads(m.group(3)))]=m.group(1)
            except ValueError: continue
    cards=index.xpath("//a["+classpath("post--pc")+"]")
    if not cards:
        raise ValueError("PUBG PC event cards not found; check page structure")
    result=[]
    for card in cards[:12]:
        names=card.xpath(".//dl["+classpath("post__description")+"]/dt")
        if not names: continue
        title=txt(names[0])
        if BLOCKED.search(title): continue
        id=lookup.get(title)
        href=card.get("href","")
        if not id:
            m=re.search(r"/events/notice/(\d+)",href)
            if m: id=m.group(1)
        if not id:
            raise ValueError("PUBG event ID not found: "+title)
        url="https://pubg.com/ko/events/notice/"+id
        periods=card.xpath(".//dl["+classpath("post__bottom")+"]/dd")
        period=txt(periods[0]) if periods else ""
        detail=fetch(url)
        inside=detail.xpath("//*["+classpath("content-template__inner")+"]")
        if not inside: raise ValueError("PUBG article content not found: "+id)
        body=inside[0][0] if len(inside[0])==1 and inside[0][0].tag=="div" else inside[0]
        sections=steam_sections(body,url)
        if re.search(r"특별\s*보급|special drops",title,re.I) and sections:
            for h,ls,img,links in sections:
                if h in ("특별 보급",) or not fields(ls)["period"]: continue
                e=make("STEAM",h,url,"pubg:"+id+":"+h,ls,img or image_of(card,STEAM),candidates=links)
                if e: result.append(e)
        else:
            ls=lines(body)
            e=make("STEAM",title,url,"pubg:"+id,ls,image_of(card,STEAM),period,candidates=participation_candidates(body,url))
            if e: result.append(e)
    return result

def kakao_sections(body,base=KBOARD):
    """Kakao month's bulletin uses ■ headings and ◇ Check-in headings."""
    out=[]; current=None
    def flush():
        if current and current[1]: out.append(current)
    for n in body:
        # Avoid assigning a link to the wrong event if one HTML block contains
        # several event headings.
        node_lines=lines(n)
        headings=0
        for s in node_lines:
            if s.startswith("■") or re.match(r"^◇\s*.*Check.in\s*\d+", s,re.I):
                flush()
                current=[re.sub(r"^[■◇]\s*","",s),[],"",[]]
                headings+=1
            elif current: current[1].append(s)
        if current and not current[2]: current[2]=image_of(n,KBOARD)
        if current and headings==0:
            current[3].extend(participation_candidates(n,base))
        elif current and headings==1:
            # Only associate direct links following the section heading in this block.
            heading_text=current[0]
            for label,url in participation_candidates(n,base):
                if heading_text in clean(txt(n)) and clean(txt(n)).find(label.strip("▶ ")) >= clean(txt(n)).find(heading_text):
                    current[3].append((label,url))
    flush()
    return out

def recent_board_row(row):
    cells=row.xpath("./td")
    if len(cells)<4 or txt(cells[0])!="이벤트": return False
    date=txt(cells[-1])
    vs=date_values(date)
    return not vs or vs[0][0] >= dt.datetime.now(KST)-dt.timedelta(days=45)

def parse_kakao(index,board,fetch):
    found=[]
    cards=index.xpath("//a["+classpath("link_item")+"]")
    if not cards: raise ValueError("Kakao current-event cards not found")
    for a in cards:
        title=txt(a)
        url=urljoin(KLIST,a.get("href",""))
        if not trusted(url) or BLOCKED.search(title): continue
        parent=a.getparent()
        summ=parent.xpath(".//*["+classpath("txt_item")+"]")
        dates=parent.xpath(".//*["+classpath("txt_date")+"]")
        summary=txt(summ[0]) if summ else ""
        period=txt(dates[0]) if dates else ""
        # General navigation and clan lounge announcements aren't specific rewards.
        if not (REWARD.search(title+" "+summary) or GAME.search(title)): continue
        ident=parse_qs(urlsplit(url).query).get("articleId",[""])[0]
        key="kakao-board:"+ident if ident else "kakao-list:"+urlsplit(url).path+":"+period
        event=make("KAKAO",title,url,key,(),image_of(parent.getparent(),KLIST),period,summary,direct=url)
        if event: found.append(event)
    rows=board.xpath("//tr[.//a["+classpath("link_subject")+"]]")
    if not rows: raise ValueError("Kakao GM board rows not found")
    for row in [r for r in rows if recent_board_row(r)][:12]:
        a=row.xpath(".//a["+classpath("link_subject")+"]")[0]
        title=title_clean(txt(a))
        if BLOCKED.search(title): continue
        url=urljoin(KBOARD,a.get("href",""))
        ident=parse_qs(urlsplit(url).query).get("articleId",[""])[0]
        if not ident or not trusted(url): continue
        # Avoid repeating the same active promotion under its separate board announcement.
        if "포인트샵" in title and any("포인트샵" in e["title"] for e in found): continue
        key="kakao-board:"+ident
        if any(e["id"]==key for e in found): continue
        detail=fetch(url)
        inside=detail.xpath("//*["+classpath("board-view__area")+"]")
        if not inside: raise ValueError("Kakao board article content not found: "+ident)
        body=inside[0]
        if re.search(r"특별\s*보급",title):
            sections=kakao_sections(body,url)
            for h,ls,img,links in sections:
                if not fields(ls)["period"]: continue
                e=make("KAKAO",h,url,key+":"+h,ls,img,candidates=links)
                if e: found.append(e)
        else:
            ls=lines(body)
            if not (REWARD.search(" ".join(ls)) or WEB.search(title) or GAME.search(title)):
                continue
            e=make("KAKAO",title,url,key,ls,image_of(body,KBOARD),candidates=participation_candidates(body,url))
            # Board documents without a verifiable event period are not posted,
            # except explicitly identified coupon codes. Avoid stale announcements.
            if e and (e["period"] or e["code"]): found.append(e)
    return found

def event_key(url, event_id):
    return hashlib.sha256((url+"\0"+event_id).encode()).hexdigest()

def destination_key(url):
    return hashlib.sha256(url.encode()).hexdigest()

def is_digest(value):
    return isinstance(value,str) and re.fullmatch(r"[0-9a-f]{64}",value) is not None

def is_message_id(value):
    return isinstance(value,str) and re.fullmatch(r"[0-9]{15,22}",value) is not None

def load_state():
    if not STATE.exists(): return {"sent":set(),"messages":{}}
    data=json.loads(STATE.read_text("utf-8"))
    # Preserve every previously sent hash; old records lack message IDs.
    if isinstance(data,list):
        data={"sent":data,"messages":{}}
    if not isinstance(data,dict):
        raise ValueError("Invalid sent-events.json; not overwriting")
    sent,messages=data.get("sent"),data.get("messages")
    if not isinstance(sent,list) or not all(is_digest(x) for x in sent) or not isinstance(messages,dict):
        raise ValueError("Invalid sent-events.json; not overwriting")
    for key,record in messages.items():
        if (key not in sent or not isinstance(record,dict)
            or record.get("platform") not in COLORS
            or not is_digest(record.get("destination"))
            or not is_message_id(record.get("message_id"))):
            raise ValueError("Invalid message record; not overwriting")
        exp=record.get("expires_at")
        if exp is not None:
            if not isinstance(exp,str) or dt.datetime.fromisoformat(exp).tzinfo is None:
                raise ValueError("Invalid expiry record; not overwriting")
    return {"sent":set(sent),"messages":messages}

def save_state(state):
    temp=STATE.with_suffix(".tmp")
    data={"sent":sorted(state["sent"]),"messages":state["messages"]}
    temp.write_text(json.dumps(data,indent=2,sort_keys=True)+"\n",encoding="utf-8")
    temp.replace(STATE)

def record_delivery(state,p,url,item,message_id):
    key=event_key(url,item["id"])
    state["sent"].add(key)
    if is_message_id(message_id):
        end=period_end(item["period"])
        state["messages"][key]={"platform":p,"destination":destination_key(url),
                               "message_id":message_id,
                               "expires_at":end.isoformat() if end else None,
                               "event_link_hash":link_digest(item)}
    save_state(state)

def cleanup_expired(state,p,urls,items):
    """Refresh recorded dates before deleting; keep sent history forever."""
    destinations={destination_key(u):u for u in urls}
    current={event_key(u,item["id"]):item for u in urls for item in items}
    errors=0
    for key,record in list(state["messages"].items()):
        if record["platform"]!=p or record["destination"] not in destinations:
            continue
        if key in current:
            # A new date on the official source overrides an old one.
            end=period_end(current[key]["period"])
            new=end.isoformat() if end else None
            if record["expires_at"]!=new:
                record["expires_at"]=new
                save_state(state)
        exp=record["expires_at"]
        if not exp or dt.datetime.fromisoformat(exp)>dt.datetime.now(KST):
            continue
        try:
            delete_message(destinations[record["destination"]],record["message_id"])
            del state["messages"][key]
            save_state(state)
            print(p+": expired message removed")
            time.sleep(0.7)
        except Exception as exc:
            errors+=1
            print(p+": expiry cleanup failed: "+type(exc).__name__+" "+str(exc))
    return errors

def link_digest(item):
    url=item.get("event_link","")
    return hashlib.sha256(url.encode()).hexdigest() if url else ""

def refresh_event_link(state,p,url,item):
    """Add a verified link to an already-delivered webhook message once."""
    key=event_key(url,item["id"])
    record=state["messages"].get(key)
    link_hash=link_digest(item)
    if not link_hash or not record or record.get("platform")!=p or record.get("destination")!=destination_key(url):
        return
    if record.get("event_link_hash")==link_hash:
        return
    if expired(item["period"]):
        return
    if edit_event_message(url,record["message_id"],item):
        record["event_link_hash"]=link_hash
        print(p+": web event link updated")
    else:
        # A manually deleted message is not recreated.
        del state["messages"][key]
        print(p+": previous message no longer exists")
    save_state(state)
    time.sleep(0.7)

def payload(item):
    p=item["platform"]
    fields_out=[]
    for name,key in [("📅 이벤트 기간","period"),("🎁 보상","reward"),("🎮 참여 방법","how"),("🎟️ 쿠폰 코드","code")]:
        if item[key]:
            fields_out.append({"name":name,"value":item[key][:1000],"inline":False})
    event_link=item.get("event_link","")
    if event_link and participation_url(event_link):
        fields_out.append({"name":"🌐 웹이벤트 참여","value":"[이벤트 페이지 바로가기]("+event_link+")","inline":False})
    if not participation_url(event_link) or event_link!=item["url"]:
        fields_out.append({"name":"🔗 공식 이벤트","value":"[자세한 내용 확인]("+item["url"]+")","inline":False})
    starts=date_values(item["period"])
    upcoming=bool(starts and starts[0][0] > dt.datetime.now(KST))
    status=" · 시작 예정" if upcoming else ""
    embed={"title":item["title"][:245],"url":item["url"],"description":p+" · "+item["category"]+status,
           "color":COLORS[p],"fields":fields_out,"footer":{"text":"PUBG EVENT | "+p+" · 공식 페이지에서 조건 확인"}}
    if item["image"]: embed["image"]={"url":item["image"]}
    return {"username":p+" EVENT","embeds":[embed],"allowed_mentions":{"parse":[]}}

def webhook_urls(p):
    secret=os.environ.get(p+"_WEBHOOK_URL","")
    urls=list(dict.fromkeys(x.strip() for x in re.split(r"[\n,]",secret) if x.strip()))
    for u in urls:
        obj=urlsplit(u)
        if obj.scheme!="https" or obj.hostname!="discord.com" or not re.fullmatch(r"/api/webhooks/\d+/[A-Za-z0-9._-]+",obj.path) or obj.query or obj.fragment:
            raise ValueError(p+" webhook URL invalid; check repository secret")
    return urls

def post(u,item):
    req=Request(u+"?wait=true",data=json.dumps(payload(item),ensure_ascii=False).encode("utf-8"),
                method="POST",headers={"Content-Type":"application/json","User-Agent":UA})
    try:
        with urlopen(req,timeout=30) as r:
            if r.status not in (200,204): raise RuntimeError("Unexpected Discord status")
            # wait=true returns the posted message. Still preserve duplicate
            # protection if a successful response lacks an ID.
            try:
                mid=json.load(r).get("id") if r.status==200 else None
            except (ValueError,AttributeError):
                mid=None
            if not is_message_id(mid):
                print(item["platform"]+": sent, but no message ID returned; auto-delete unavailable")
                return None
            return mid
    except HTTPError as e:
        raise RuntimeError("Discord HTTP "+str(e.code)) from None
    except URLError:
        raise RuntimeError("Discord connection failed") from None

def edit_event_message(url,message_id,item):
    if not is_message_id(message_id): raise ValueError("Invalid message ID")
    generated=payload(item)
    # Username/avatar belong to POST, not PATCH. Preserve the webhook identity.
    data={"embeds":generated["embeds"],"allowed_mentions":{"parse":[]}}
    req=Request(url+"/messages/"+message_id,data=json.dumps(data,ensure_ascii=False).encode("utf-8"),
                method="PATCH",headers={"Content-Type":"application/json","User-Agent":UA})
    try:
        with urlopen(req,timeout=30) as r:
            if r.status!=200: raise RuntimeError("Unexpected Discord edit status")
            return True
    except HTTPError as e:
        if e.code==404:
            try:
                if json.load(e).get("code")==10008: return False
            except (ValueError,AttributeError):
                pass
        raise RuntimeError("Discord PATCH HTTP "+str(e.code)) from None
    except URLError:
        raise RuntimeError("Discord edit connection failed") from None

def delete_message(url,message_id):
    if not is_message_id(message_id): raise ValueError("Invalid message ID")
    req=Request(url+"/messages/"+message_id,method="DELETE",headers={"User-Agent":UA})
    try:
        with urlopen(req,timeout=30) as r:
            if r.status!=204: raise RuntimeError("Unexpected Discord deletion status")
    except HTTPError as e:
        if e.code==404:
            # Unknown Message = already gone; do not treat Unknown Webhook as success.
            try:
                if json.load(e).get("code")==10008: return
            except (ValueError,AttributeError):
                pass
        raise RuntimeError("Discord DELETE HTTP "+str(e.code)) from None
    except URLError:
        raise RuntimeError("Discord deletion connection failed") from None

def collect(p):
    if p=="STEAM": return parse_steam(get(STEAM),get)
    return parse_kakao(get(KLIST),get(KBOARD),get)

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--mode",choices=["preview","send"],default="preview")
    arg=parser.parse_args()
    state=load_state()
    errors=0
    # Fetch independently so one platform failing doesn't block the other.
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        pending={p:pool.submit(collect,p) for p in COLORS}
        for p,future in pending.items():
            try:
                items=future.result()
                print(f"{p}: {len(items)} matching events")
                urls=webhook_urls(p) if arg.mode=="send" else []
                if arg.mode=="send" and not urls:
                    print(p+": no webhook configured (skipped)")
                if arg.mode=="send":
                    # Never delete when this platform failed to collect its official pages.
                    errors+=cleanup_expired(state,p,urls,items)
                for item in items:
                    print(p+": "+item["title"]+" | "+(item["period"] or "공식 링크 확인"))
                    if arg.mode=="preview":
                        print(json.dumps(payload(item),ensure_ascii=False)); continue
                    for u in urls:
                        key=event_key(u,item["id"])
                        if key in state["sent"]:
                            try:
                                refresh_event_link(state,p,u,item)
                            except Exception as exc:
                                errors+=1
                                print(p+": link update failed: "+type(exc).__name__+" "+str(exc))
                            continue
                        if expired(item["period"]): continue
                        try:
                            mid=post(u,item)
                            record_delivery(state,p,u,item,mid)
                            time.sleep(0.7)
                            print(p+": sent")
                        except Exception as exc:
                            errors+=1
                            print(p+": send failed: "+type(exc).__name__+" "+str(exc))
            except Exception as exc:
                errors+=1
                print(p+": collection failed: "+type(exc).__name__+" "+str(exc))
    return int(errors>0)

if __name__=="__main__":
    sys.exit(main())
