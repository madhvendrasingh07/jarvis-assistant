"""
Answers Jarvis can give without any AI key: maths, weather and facts.

  * Maths is worked out on the laptop itself.
  * Weather comes from Open-Meteo (free, no key, no sign-up).
  * Facts come from Wikipedia (free, no key, no sign-up).

Nothing personal is sent anywhere: the weather service only gets a city name,
and Wikipedia only gets the question's topic.
"""

from __future__ import annotations

import ast
import datetime as _dt
import json
import logging
import math
import operator
import re
import urllib.parse
import urllib.request

log = logging.getLogger("jarvis")

USER_AGENT = "JarvisHomeAssistant/1.0 (personal voice assistant for Windows)"


def fetch_json(url: str, timeout: float = 8.0):
    """Download a JSON answer. Tests replace this function."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


# ----------------------------------------------------------- spoken numbers ----
_UNITS = {
    "zero": 0, "oh": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
         "eighty": 80, "ninety": 90}
_SCALES = {"thousand": 10 ** 3, "lakh": 10 ** 5, "lakhs": 10 ** 5, "lac": 10 ** 5, "million": 10 ** 6,
           "crore": 10 ** 7, "crores": 10 ** 7, "billion": 10 ** 9}
_NUMBER_WORDS = set(_UNITS) | set(_TENS) | set(_SCALES) | {"hundred", "a"}


def _words_value(words: list[str]) -> float | None:
    total, current, seen = 0, 0, False
    for w in words:
        if w in _UNITS:
            current += _UNITS[w]
        elif w in _TENS:
            current += _TENS[w]
        elif w == "hundred":
            current = (current or 1) * 100
        elif w in _SCALES:
            total += (current or 1) * _SCALES[w]
            current = 0
        elif w == "a":
            current += 1
        elif re.fullmatch(r"\d+(\.\d+)?", w):
            current += float(w) if "." in w else int(w)
        else:
            return None
        seen = True
    return total + current if seen else None


def words_to_numbers(text: str) -> str:
    """'two thousand five hundred forty five into thirty four' -> '2545 into 34'."""
    text = re.sub(r"(?<=\d),(?=\d{2,3}\b)", "", text)          # 2,545 -> 2545
    text = re.sub(r"(\d)\s*-\s*(?=[a-z])", r"\1 ", text)
    tokens = re.findall(r"\d+(?:\.\d+)?|[a-z']+|[^\sa-z\d]", text.lower().replace("-", " - "))
    out: list[str] = []
    i = 0
    while i < len(tokens):
        if tokens[i] in _NUMBER_WORDS - {"a"} or re.fullmatch(r"\d+(\.\d+)?", tokens[i]):
            j = i
            group: list[str] = []
            while j < len(tokens) and (tokens[j] in _NUMBER_WORDS or re.fullmatch(r"\d+(\.\d+)?", tokens[j])
                                       or (tokens[j] == "and" and group and j + 1 < len(tokens)
                                           and tokens[j + 1] in _NUMBER_WORDS - {"a"})):
                if tokens[j] == "a" and not (j + 1 < len(tokens) and tokens[j + 1] in ("hundred", *_SCALES)):
                    break
                if tokens[j] != "and":
                    if group and re.fullmatch(r"\d+(\.\d+)?", tokens[j]) and \
                            re.fullmatch(r"\d+(\.\d+)?", group[-1]):
                        break                                   # "5 3" are two numbers
                    group.append(tokens[j])
                j += 1
            value = _words_value(group)
            if value is None:
                out.append(tokens[i])
                i += 1
                continue
            # decimals: "three point one four"
            if j + 1 < len(tokens) and tokens[j] == "point":
                k = j + 1
                digits = ""
                while k < len(tokens) and (tokens[k] in _UNITS and _UNITS[tokens[k]] < 10 or tokens[k].isdigit()):
                    digits += str(_UNITS[tokens[k]]) if tokens[k] in _UNITS else tokens[k]
                    k += 1
                if digits:
                    value = float(f"{int(value)}.{digits}")
                    j = k
            out.append(str(int(value)) if float(value).is_integer() else str(value))
            i = j
        else:
            out.append(tokens[i])
            i += 1
    return " ".join(out)


# -------------------------------------------------------------------- maths ----
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Mod: operator.mod, ast.Pow: operator.pow, ast.FloorDiv: operator.floordiv}
_FUNCS = {"sqrt": math.sqrt, "cbrt": lambda x: math.copysign(abs(x) ** (1 / 3), x),
          "sin": lambda x: math.sin(math.radians(x)), "cos": lambda x: math.cos(math.radians(x)),
          "tan": lambda x: math.tan(math.radians(x)), "log": math.log10, "ln": math.log,
          "factorial": lambda x: math.factorial(int(x)) if x == int(x) and 0 <= x <= 170 else math.nan}


def _eval(node):
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        v = _eval(node.operand)
        return v if isinstance(node.op, ast.UAdd) else -v
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
        left, right = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and (abs(right) > 1000 or abs(left) > 1e6 and right > 10):
            raise ValueError("too big")
        return _OPS[type(node.op)](left, right)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS \
            and len(node.args) == 1 and not node.keywords:
        return _FUNCS[node.func.id](_eval(node.args[0]))
    raise ValueError("not plain maths")


_LEAD = re.compile(r"^(?:jarvis\s+)?(?:(?:please|can you|could you|tell me|so|ok|okay|hey)\s+)*"
                   r"(?:what(?:'s| is| s)|what are|how much is|how much|calculate|compute|solve|work out|"
                   r"find|figure out|whats)?\s*")

_PHRASES = [
    (r"\bsquare root of\b", " sqrt "), (r"\broot of\b", " sqrt "), (r"\bcube root of\b", " cbrt "),
    (r"\bfactorial of\b", " factorial "), (r"\blog of\b", " log "), (r"\bsine of\b|\bsin of\b", " sin "),
    (r"\bcosine of\b|\bcos of\b", " cos "), (r"\btangent of\b|\btan of\b", " tan "),
    (r"\bmultiplied by\b|\btimes\b|\binto\b|\bmultiply\b|\bx\b|×|\bstar\b|\basterisk\b", " * "),
    (r"\bdivided by\b|\bdivide by\b|\bdivided\b|\bover\b|\bby\b|÷|\bslash\b", " / "),
    (r"\bplus\b|\badd\b|\band\b", " + "), (r"\bminus\b|\bsubtract\b|\bless\b", " - "),
    (r"\bto the power of\b|\bto the power\b|\braised to\b|\bpower\b|\^", " ** "),
    (r"\bsquared\b", " ** 2 "), (r"\bcubed\b", " ** 3 "),
    (r"\bpercent of\b|% of\b", " / 100 * "), (r"\bpercent\b|%", " / 100 "),
    (r"\bmod(?:ulo)?\b|\bremainder of\b", " % "),
    (r"\bopen bracket\b", " ( "), (r"\bclose bracket\b", " ) "),
]


def solve_maths(question: str) -> str | None:
    """Work out a maths question said out loud. Returns a short spoken answer, or None."""
    text = question.lower().strip().rstrip("?.! ")
    text = _LEAD.sub("", text)
    text = re.sub(r"^(?:the )?(?:answer (?:to|of)|value of|result of)\s+", "", text)
    text = words_to_numbers(text)
    if not re.search(r"\d", text):
        return None
    expr = text
    for pattern, repl in _PHRASES:
        expr = re.sub(pattern, repl, expr)
    expr = re.sub(r"\b(equals|equal to|is|the|of|number)\b", " ", expr)
    expr = re.sub(r"(sqrt|cbrt|factorial|log|ln|sin|cos|tan)\s+(\d+(?:\.\d+)?)", r"\1(\2)", expr)
    expr = re.sub(r"\s+", " ", expr).strip()
    if not re.fullmatch(r"[\d.+\-*/%() a-z]+", expr) or re.search(r"[a-z]", re.sub(
            r"\b(sqrt|cbrt|factorial|log|ln|sin|cos|tan)\(", "", expr)):
        return None
    if not re.search(r"[+\-*/%]|\b(sqrt|cbrt|factorial|log|ln|sin|cos|tan)\(", expr):
        return None
    try:
        value = _eval(ast.parse(expr, mode="eval"))
    except ZeroDivisionError:
        return "You can't divide by zero, I'm afraid."
    except Exception:
        return None
    if isinstance(value, complex) or value != value or value in (math.inf, -math.inf):
        return None
    spoken = speak_number(value)
    return f"That's about {spoken}." if not float(value).is_integer() and abs(value - round(value, 4)) > 1e-12 \
        else f"That's {spoken}."


def speak_number(value: float) -> str:
    if abs(value) >= 1e15:
        return f"{value:.3e}".replace("e+", " times ten to the power of ")
    if float(value).is_integer():
        return f"{int(value):,}"
    text = f"{value:,.4f}".rstrip("0").rstrip(".")
    if text in ("0", "-0"):
        return f"{value:.3g}"
    return text


# ------------------------------------------------------------------ weather ----
WEATHER_CODES = {
    0: "clear skies", 1: "mainly clear skies", 2: "partly cloudy skies", 3: "overcast skies", 45: "fog",
    48: "freezing fog", 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle",
    57: "heavy freezing drizzle", 61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain",
    67: "heavy freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
    80: "light showers", 81: "rain showers", 82: "heavy showers", 85: "snow showers", 86: "heavy snow showers",
    95: "thunderstorms", 96: "thunderstorms with hail", 97: "heavy thunderstorms", 99: "thunderstorms with hail",
}

_WEATHER_WORDS = re.compile(r"\b(weather|temperature|forecast|raining|rain|hot|cold|humid|humidity|"
                            r"sunny|cloudy|umbrella|degrees|windy|snow)\b")


def is_weather_question(text: str) -> bool:
    t = text.lower()
    if not _WEATHER_WORDS.search(t):
        return False
    return bool(re.search(r"\b(weather|temperature|forecast|degrees|humidity)\b", t)
                or re.search(r"\b(will it|is it|going to|should i|do i need)\b", t))


def weather_city(text: str) -> str | None:
    """'what's the weather in new delhi tomorrow' -> 'new delhi'."""
    m = re.search(r"\b(?:in|at|for|of)\s+([a-z][a-z .'-]{1,40}?)\s*(?:\b(?:today|tomorrow|tonight|now|right now|"
                  r"this week|this morning|this evening|please|sir)\b.*)?[?.!]*$", text.lower())
    if not m:
        return None
    city = m.group(1).strip(" .'-")
    if city in ("the", "my city", "my area", "here", "outside", "my place", "the morning", "the evening", "today"):
        return None
    return city or None


def get_weather(city: str, when: str = "today") -> str | None:
    """A short spoken weather report for a city, or None if the city wasn't found or the service is down."""
    place = fetch_json("https://geocoding-api.open-meteo.com/v1/search?"
                       + urllib.parse.urlencode({"name": city, "count": 1, "language": "en", "format": "json"}))
    results = (place or {}).get("results") or []
    if not results:
        name, _, rest = city.partition(",")
        if rest:
            return get_weather(name.strip(), when)
        return None
    p = results[0]
    data = fetch_json("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode({
        "latitude": p["latitude"], "longitude": p["longitude"],
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
        "timezone": "auto", "forecast_days": 2}))
    town = p.get("name") or city.title()
    daily = data.get("daily") or {}

    def day(i, key):
        try:
            return daily[key][i]
        except (KeyError, IndexError, TypeError):
            return None

    def deg(x):
        return f"{round(x)} degrees" if x is not None else "unknown"

    if when == "tomorrow":
        sky = WEATHER_CODES.get(day(1, "weather_code"), "mixed weather")
        rain = day(1, "precipitation_probability_max")
        line = (f"Tomorrow in {town}: {sky}, with a high of {deg(day(1, 'temperature_2m_max'))} "
                f"and a low of {deg(day(1, 'temperature_2m_min'))}.")
        if rain is not None:
            line += f" The chance of rain is {round(rain)} percent."
        return line
    cur = data.get("current") or {}
    sky = WEATHER_CODES.get(cur.get("weather_code"), "mixed weather")
    line = f"In {town} it's {deg(cur.get('temperature_2m'))} with {sky}."
    feels = cur.get("apparent_temperature")
    if feels is not None and cur.get("temperature_2m") is not None and \
            abs(feels - cur["temperature_2m"]) >= 2:
        line += f" It feels like {round(feels)}."
    hi, lo, rain = day(0, "temperature_2m_max"), day(0, "temperature_2m_min"), day(0, "precipitation_probability_max")
    if hi is not None and lo is not None:
        line += f" Today's high is {round(hi)} and the low is {round(lo)}."
    if rain is not None:
        line += (f" There's a {round(rain)} percent chance of rain, so take an umbrella." if rain >= 50
                 else f" The chance of rain is {round(rain)} percent.")
    return line


# -------------------------------------------------------------- Wikipedia ----
_ABBREVIATIONS = [
    (r"\bp\.? ?m\b", "prime minister"), (r"\bc\.? ?m\b", "chief minister"), (r"\bc\.? ?e\.? ?o\b", "ceo"),
    (r"\bu\.? ?s\.? ?a\b|\bu\.? ?s\b|\bamerica\b", "united states"), (r"\bu\.? ?k\b|\bbritain\b", "united kingdom"),
    (r"\bu\.? ?a\.? ?e\b", "united arab emirates"), (r"\bpresident of india\b", "president of india"),
]

_QUESTION_LEAD = re.compile(
    r"^(?:jarvis\s+)?(?:(?:please|can you|could you|do you know|tell me|hey|ok|okay|so|and)\s+)*"
    r"(?:who(?:'s| is| was| are| were| s)|what(?:'s| is| was| are| were| s)|where(?:'s| is| are)|"
    r"when (?:is|was|did)|tell me about|tell me something about|explain|define|meaning of|"
    r"what do you know about|who invented|who discovered|who founded|who made|who wrote)?\s*")


def wiki_topic(question: str) -> str:
    t = question.lower().strip().rstrip("?.! ")
    for pattern, repl in _ABBREVIATIONS:
        t = re.sub(pattern, repl, t)
    lead = _QUESTION_LEAD.match(t)
    verb = re.match(r"^.*?\b(invented|discovered|founded|made|wrote)\b", t)
    t = t[lead.end():] if lead else t
    t = re.sub(r"^about\s+", "", t)
    t = re.sub(r"^(?:the |a |an )?(?:current |present |new |today's )?", "", t)
    t = re.sub(r"\b(right now|currently|these days|nowadays|today|at the moment)\b", "", t)
    if verb and verb.group(1) not in t:
        t = t.strip()
    return re.sub(r"\s+", " ", t).strip()


def _speakable(text: str) -> str:
    text = re.sub(r"\s*\([^()]*\)", "", text)          # pronunciations, dates in brackets
    text = re.sub(r"\s*\([^()]*\)", "", text)
    text = re.sub(r"\[[^\]]*\]", "", text)
    text = re.sub(r"\s+([,.;])", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])", text)
    out, buf = [], ""
    for p in parts:                                     # keep "Dr. Smith" or "U.S. Army" together
        buf = f"{buf} {p}".strip() if buf else p
        if re.search(r"\b(?:Dr|Mr|Mrs|Ms|St|No|Jr|Sr|vs|U\.S|U\.K|i\.e|e\.g)\.$", buf) or re.search(r"\b[A-Z]\.$", buf):
            continue
        out.append(buf)
        buf = ""
    if buf:
        out.append(buf)
    return out


def wiki_answer(question: str, max_chars: int = 380) -> str | None:
    """A short spoken answer from Wikipedia, or None."""
    topic = wiki_topic(question)
    if len(topic) < 2:
        return None
    data = fetch_json("https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode({
        "action": "query", "format": "json", "formatversion": 2, "generator": "search", "gsrsearch": topic,
        "gsrlimit": 1, "gsrnamespace": 0, "prop": "extracts", "exintro": 1, "explaintext": 1, "redirects": 1}))
    pages = ((data or {}).get("query") or {}).get("pages") or []
    if isinstance(pages, dict):
        pages = list(pages.values())
    pages = [p for p in pages if p.get("extract")]
    if not pages:
        return None
    pages.sort(key=lambda p: p.get("index", 0))
    extract = _speakable(pages[0]["extract"].split("\n")[0] if pages[0]["extract"].split("\n")[0].strip()
                         else pages[0]["extract"])
    if "may refer to" in extract[:200]:
        return None
    sentences = _sentences(_speakable(pages[0]["extract"].replace("\n", " ")))
    if not sentences:
        return None
    asks_who = bool(re.match(r"^(?:.*\b)?who\b", question.lower()))
    chosen: list[str] = []
    if asks_who:
        for s in sentences:
            if re.search(r"\b(current|incumbent|currently|since \d{4}|serving since|has served|has been)\b", s, re.I):
                chosen = [s]
                break
    if not chosen:
        chosen = sentences[:1]
        if len(chosen[0]) < 160 and len(sentences) > 1:
            chosen.append(sentences[1])
    answer = " ".join(chosen)
    if len(answer) > max_chars:
        cut = answer[:max_chars]
        answer = cut[:cut.rfind(",")] + "." if "," in cut[120:] else cut.rsplit(" ", 1)[0] + "."
    return answer


# ---------------------------------------------------------- name and date ----
def asks_my_name(text: str) -> bool:
    t = text.lower().strip().rstrip("?.! ")
    return bool(re.search(r"\b(what(?:'s| is| s)? my name|do you know my name|who am i|say my name|"
                          r"tell me my name|remember my name)\b", t))


_MADE = r"(created|create|made|make|built|build|developed|develop|designed|design|programmed|program|coded|code|invented|invent|wrote|write|trained|train)"
_WHO_MADE_YOU = [
    re.compile(r"\bwho\b(?:\s+\w+){0,3}?\s+" + _MADE + r"\s+(you|jarvis)\b"),        # who created you / who has made jarvis
    re.compile(r"\b(who('s| is| s|s)|what('s| is| s))\s+(your|jarvis's|jarvis)\s+(creator|maker|developer|inventor|"
               r"founder|programmer|designer|father|dad|daddy|boss|owner|master)\b"),
    re.compile(r"\bwho\s+(are|were)\s+you\s+(created|made|built|developed|designed|programmed|coded)\s+by\b"),
    re.compile(r"\b(by whom|by who)\s+(are|were)\s+you\s+" + _MADE + r"\b"),
    re.compile(r"\b(tell me about|who is)\s+(your|the)\s+(creator|maker|developer)\b"),
    re.compile(r"\bwho('s| is| s|s)?\s+behind\s+(you|jarvis)\b"),
]


def asks_who_made_you(text: str) -> bool:
    """'Jarvis, who created you?', 'who developed you', 'who is your creator', 'who made you Jarvis'.
    Also when the speech model misheard 'Jarvis' at the start ('john who created you')."""
    t = re.sub(r"[^a-z' ]+", " ", (text or "").lower())
    t = re.sub(r"\s+", " ", t).strip()
    return any(r.search(t) for r in _WHO_MADE_YOU)


def told_my_name(text: str) -> str | None:
    m = re.search(r"\b(?:my name is|my name's|i am called|i'm called|call me by my name)\s+([a-z][a-z' -]{0,30})$",
                  text.lower().strip().rstrip("?.! "))
    if not m:
        return None
    name = re.sub(r"\b(sir|jarvis|please|ok|okay)\b", "", m.group(1)).strip(" -'")
    return name.title() if name else None


def date_answer(text: str, now: _dt.datetime | None = None) -> str | None:
    t = text.lower().strip().rstrip("?.! ")
    now = now or _dt.datetime.now()
    if re.search(r"\bwhat year is it\b|\bwhich year is it\b|\bcurrent year\b", t):
        return f"It's {now.year}."
    if re.search(r"\b(what(?:'s| is)? (?:the )?day (?:is it )?tomorrow|what day will it be tomorrow|"
                 r"tomorrow's date|what(?:'s| is) the date tomorrow)\b", t):
        d = now + _dt.timedelta(days=1)
        return d.strftime("Tomorrow is %A, the %d of %B.").replace(" the 0", " the ")
    if re.search(r"\b(what(?:'s| is)? (?:the |today's )?date|what day is (?:it|today)|which day is (?:it|today)|"
                 r"today's date|what(?:'s| is) today|what month is it)\b", t):
        return now.strftime("It's %A, the %d of %B %Y.").replace(" the 0", " the ")
    return None
