"""Farmer-facing language for the research engine's season studies.

The engine compares months, seasons and sites and explains differences in
domain-neutral terms. This module says the results in the grower's language:
what was found, what caused it, and what the board did about it. It renders
only what a finding's numbers support; a difference no tested condition
accounts for is called unexplained, never guessed at.
"""

import datetime as dt

MONTHS = {
    "ca": ("gener", "febrer", "març", "abril", "maig", "juny", "juliol", "agost",
           "setembre", "octubre", "novembre", "desembre"),
    "es": ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
           "septiembre", "octubre", "noviembre", "diciembre"),
    "en": ("January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December"),
}

DISEASES = {
    "ca": {"powdery_mildew": "oïdi", "black_rot": "black rot", "downy_mildew": "míldiu"},
    "es": {"powdery_mildew": "oídio", "black_rot": "black rot", "downy_mildew": "mildiu"},
    "en": {"powdery_mildew": "powdery mildew", "black_rot": "black rot",
           "downy_mildew": "downy mildew"},
}

# How each disease study counts its days, in the reader's words.
OUTCOMES = {
    "ca": {"powdery_mildew": "dies de risc alt d'oïdi", "black_rot": "dies d'infecció de black rot",
           "downy_mildew": "dies d'infecció de míldiu"},
    "es": {"powdery_mildew": "días de riesgo alto de oídio", "black_rot": "días de infección de black rot",
           "downy_mildew": "días de infección de mildiu"},
    "en": {"powdery_mildew": "powdery mildew high-risk days", "black_rot": "black rot infection days",
           "downy_mildew": "downy mildew infection days"},
}

# Conditions a comparison may identify as the cause, stated as a count of days.
DRIVERS = {
    "ca": {
        "favourable_hours": "dies amb 6 hores seguides o més entre 21 i 29 °C (quan el fong creix més de pressa)",
        "hot_stress": "dies que arriben a 35 °C (la calor atura el fong en aquest model)",
        "wet_hours": "dies amb 10 hores humides o més",
        "rain_day": "dies amb 2 mm de pluja o més",
    },
    "es": {
        "favourable_hours": "días con 6 horas seguidas o más entre 21 y 29 °C (cuando el hongo crece más deprisa)",
        "hot_stress": "días que llegan a 35 °C (el calor detiene el hongo en este modelo)",
        "wet_hours": "días con 10 horas húmedas o más",
        "rain_day": "días con 2 mm de lluvia o más",
    },
    "en": {
        "favourable_hours": "days with 6 or more consecutive hours at 21-29 °C (when the fungus grows fastest)",
        "hot_stress": "days reaching 35 °C (heat stops the fungus in this model)",
        "wet_hours": "days with 10 or more wet hours",
        "rain_day": "days with 2 mm of rain or more",
    },
}
MEAN_DRIVERS = {
    "ca": {"max_temperature": "temperatura màxima mitjana", "mean_temperature": "temperatura mitjana"},
    "es": {"max_temperature": "temperatura máxima media", "mean_temperature": "temperatura media"},
    "en": {"max_temperature": "mean daily maximum", "mean_temperature": "mean temperature"},
}

WEATHER = {
    "ca": {"rain": "pluja", "wet_hours": "hores humides", "heat_days": "dies ≥30 °C",
           "mean_temperature": "temperatura mitjana"},
    "es": {"rain": "lluvia", "wet_hours": "horas húmedas", "heat_days": "días ≥30 °C",
           "mean_temperature": "temperatura media"},
    "en": {"rain": "rain", "wet_hours": "wet hours", "heat_days": "days ≥30 °C",
           "mean_temperature": "mean temperature"},
}
WEATHER_UNITS = {"rain": "mm", "wet_hours": "h", "heat_days": "", "mean_temperature": "°C"}

# How a month that is beyond every earlier season is described, per direction.
EXTREMES = {
    "ca": {
        ("rain", "below"): "el més sec", ("rain", "above"): "el més plujós",
        ("mean_temperature", "above"): "el més càlid", ("mean_temperature", "below"): "el més fresc",
        ("wet_hours", "above"): "el que té més hores humides",
        ("wet_hours", "below"): "el que té menys hores humides",
        ("heat_days", "above"): "el que té més dies ≥30 °C",
        ("heat_days", "below"): "el que té menys dies ≥30 °C",
    },
    "es": {
        ("rain", "below"): "el más seco", ("rain", "above"): "el más lluvioso",
        ("mean_temperature", "above"): "el más cálido", ("mean_temperature", "below"): "el más fresco",
        ("wet_hours", "above"): "el que tiene más horas húmedas",
        ("wet_hours", "below"): "el que tiene menos horas húmedas",
        ("heat_days", "above"): "el que tiene más días ≥30 °C",
        ("heat_days", "below"): "el que tiene menos días ≥30 °C",
    },
    "en": {
        ("rain", "below"): "the driest", ("rain", "above"): "the wettest",
        ("mean_temperature", "above"): "the warmest", ("mean_temperature", "below"): "the coolest",
        ("wet_hours", "above"): "the one with the most wet hours",
        ("wet_hours", "below"): "the one with the fewest wet hours",
        ("heat_days", "above"): "the one with the most days ≥30 °C",
        ("heat_days", "below"): "the one with the fewest days ≥30 °C",
    },
}

TEXTS = {
    "ca": {
        "finding_title": "Troballa de recerca: {topic}",
        "topic_record": "el risc {of_disease} a {site} estava subestimat",
        "topic_sites": "{disease}, {site} davant de {other}",
        "topic_seasons": "{disease} a {site}, aquest {month} davant de l'any passat",
        "intro_record": "{site}: he comparat el meu registre {of_disease} ({period}) amb el mateix model recalculat amb el registre públic complet de l'estació {station} (Meteocat).",
        "intro_sites": "{site}: he comparat aquesta temporada (des del {start}) amb {other}{distance}, amb els mateixos models i el temps públic de cada estació.",
        "intro_seasons": "{site}: he comparat {period} amb els mateixos dies de {year}.",
        "found_record": "Què he trobat: {outcome}: el meu registre en mostra {a} de {an}; el registre complet en dona {b} de {bn}.",
        "found_sites": "Què he trobat: {outcome}: {a} de {an} dies aquí i {b} de {bn} {at_other}.",
        "found_seasons": "Què he trobat: {outcome}: {a} de {an} dies enguany i {b} de {bn} l'any passat.",
        "cause_record": "Causa: el temps que tinc desat és incomplet. {incomplete} de {days} dies només tenen {hours} de 24 hores{clock}, i al model li falten les hores de la tarda.",
        "clock": " (lectures de {first} a {last} h)",
        "cause_incomplete_side": "Causa probable: el registre de {side} és incomplet ({incomplete} de {days} dies amb menys de 20 hores), de manera que la diferència pot no ser real.",
        "cause_conditions": "Causa: {driver}: {a} aquí davant de {b}{where}. Explica aproximadament el {share}% de la diferència.",
        "also": "També hi contribueix: {driver}: {a} davant de {b}.",
        "means": "Referència: {label} {a} °C davant de {b} °C.",
        "cause_unexplained": "Causa: cap de les condicions que comprovo (calor, hores humides, pluja) no explica la major part de la diferència; mantinc la pregunta oberta.",
        "where_sites": " {at_other}",
        "where_seasons": " l'any passat",
        "action_record": "Què faig: el tauler torna a descarregar els dies incomplets i la propera actualització recalcula el risc amb dies complets.",
        "ask": "Ho veieu a la vinya? Una resposta breu m'ajuda a contrastar-ho.",
        "ask_record": "Heu vist {disease} a la vinya aquest mes? Una resposta breu m'ajuda a contrastar el risc recalculat.",
        "study_title": "Quadern de recerca: {month} {year}",
        "study_intro": "{site} · dades {until_end} · models recalculats amb el registre públic complet de Meteocat",
        "pressure": "Pressió de malalties aquest mes (dies de risc alt als models):",
        "pressure_line": "• {disease}: {value} de {days} dies{context}",
        "vs_previous": "{month}: {value}/{days}",
        "vs_earlier": "mateixos dies de {items}",
        "persistent": "alt gairebé cada dia {since_month}",
        "absent": "cap dia aquesta temporada",
        "above_all": "el més alt de les {n} temporades anteriors",
        "below_all": "el més baix de les {n} temporades anteriors",
        "weather": "Temps aquest mes: {items}.",
        "season": "Temporada {since_start} (entre parèntesis, el mateix tram de les temporades anteriors): {items}.",
        "sites": "Davant {of_other}{distance}, des de l'1 d'abril: {items}.",
        "site_item": "{disease} {a} davant de {b} dies",
        "site_cause": "Causa principal ({disease}): {driver}: {a} aquí davant de {b}.",
        "record_ok": "Registre del temps: complet els darrers {days} dies.",
        "record_minor": "Registre del temps: a {incomplete} dels darrers {days} dies hi falten hores (tram més llarg: {run} dies); no canvia les comparacions.",
        "anomaly": "He trobat una anomalia respecte dels mateixos dies de les {n} temporades anteriors: aquest mes és {items}.",
        "and": " i ",
        "record_gap": "Registre del temps: {incomplete} dels darrers {days} dies només tenen {hours} de 24 hores; el tauler els torna a descarregar.",
        "fields_shared": "{fields} comparteixen l'estació {station}: el risc dels models és idèntic. Les diferències entre camps només poden venir de les vostres observacions.",
        "none": "Encara no tinc resultats d'estudi complets.",
    },
    "es": {
        "finding_title": "Hallazgo de investigación: {topic}",
        "topic_record": "el riesgo {of_disease} en {site} estaba subestimado",
        "topic_sites": "{disease}, {site} frente a {other}",
        "topic_seasons": "{disease} en {site}, este {month} frente al año pasado",
        "intro_record": "{site}: he comparado mi registro {of_disease} ({period}) con el mismo modelo recalculado con el registro público completo de la estación {station} (Meteocat).",
        "intro_sites": "{site}: he comparado esta temporada (desde el {start}) con {other}{distance}, con los mismos modelos y el tiempo público de cada estación.",
        "intro_seasons": "{site}: he comparado {period} con los mismos días de {year}.",
        "found_record": "Qué he encontrado: {outcome}: mi registro muestra {a} de {an}; el registro completo da {b} de {bn}.",
        "found_sites": "Qué he encontrado: {outcome}: {a} de {an} días aquí y {b} de {bn} {at_other}.",
        "found_seasons": "Qué he encontrado: {outcome}: {a} de {an} días este año y {b} de {bn} el año pasado.",
        "cause_record": "Causa: el tiempo que tengo guardado está incompleto. {incomplete} de {days} días solo tienen {hours} de 24 horas{clock}, y al modelo le faltan las horas de la tarde.",
        "clock": " (lecturas de {first} a {last} h)",
        "cause_incomplete_side": "Causa probable: el registro de {side} está incompleto ({incomplete} de {days} días con menos de 20 horas), así que la diferencia puede no ser real.",
        "cause_conditions": "Causa: {driver}: {a} aquí frente a {b}{where}. Explica aproximadamente el {share}% de la diferencia.",
        "also": "También contribuye: {driver}: {a} frente a {b}.",
        "means": "Referencia: {label} {a} °C frente a {b} °C.",
        "cause_unexplained": "Causa: ninguna de las condiciones que compruebo (calor, horas húmedas, lluvia) explica la mayor parte de la diferencia; mantengo la pregunta abierta.",
        "where_sites": " {at_other}",
        "where_seasons": " el año pasado",
        "action_record": "Qué hago: el tablero vuelve a descargar los días incompletos y la próxima actualización recalcula el riesgo con días completos.",
        "ask": "¿Lo ve en la viña? Una respuesta breve me ayuda a contrastarlo.",
        "ask_record": "¿Ha visto {disease} en la viña este mes? Una respuesta breve me ayuda a contrastar el riesgo recalculado.",
        "study_title": "Cuaderno de investigación: {month} {year}",
        "study_intro": "{site} · datos {until_end} · modelos recalculados con el registro público completo de Meteocat",
        "pressure": "Presión de enfermedades este mes (días de riesgo alto en los modelos):",
        "pressure_line": "• {disease}: {value} de {days} días{context}",
        "vs_previous": "{month}: {value}/{days}",
        "vs_earlier": "mismos días de {items}",
        "persistent": "alto casi cada día {since_month}",
        "absent": "ningún día esta temporada",
        "above_all": "el más alto de las {n} temporadas anteriores",
        "below_all": "el más bajo de las {n} temporadas anteriores",
        "weather": "Tiempo este mes: {items}.",
        "season": "Temporada {since_start} (entre paréntesis, el mismo tramo de las temporadas anteriores): {items}.",
        "sites": "Frente {to_other}{distance}, desde el 1 de abril: {items}.",
        "site_item": "{disease} {a} frente a {b} días",
        "site_cause": "Causa principal ({disease}): {driver}: {a} aquí frente a {b}.",
        "record_ok": "Registro del tiempo: completo los últimos {days} días.",
        "record_minor": "Registro del tiempo: en {incomplete} de los últimos {days} días faltan horas (tramo más largo: {run} días); no cambia las comparaciones.",
        "anomaly": "He encontrado una anomalía frente a los mismos días de las {n} temporadas anteriores: este mes es {items}.",
        "and": " y ",
        "record_gap": "Registro del tiempo: {incomplete} de los últimos {days} días solo tienen {hours} de 24 horas; el tablero los vuelve a descargar.",
        "fields_shared": "{fields} comparten la estación {station}: el riesgo de los modelos es idéntico. Las diferencias entre campos solo pueden venir de sus observaciones.",
        "none": "Aún no tengo resultados de estudio completos.",
    },
    "en": {
        "finding_title": "Research finding: {topic}",
        "topic_record": "{of_disease} risk at {site} was underestimated",
        "topic_sites": "{disease}, {site} against {other}",
        "topic_seasons": "{disease} at {site}, this {month} against last season",
        "intro_record": "{site}: I compared my {of_disease} record ({period}) with the same model recomputed from the complete public record of station {station} (Meteocat).",
        "intro_sites": "{site}: I compared this season (since {start}) with {other}{distance}, using the same models on each station's public weather.",
        "intro_seasons": "{site}: I compared {period} with the same days of {year}.",
        "found_record": "What I found: {outcome}: my record shows {a} of {an}; the complete record gives {b} of {bn}.",
        "found_sites": "What I found: {outcome}: {a} of {an} days here and {b} of {bn} {at_other}.",
        "found_seasons": "What I found: {outcome}: {a} of {an} days this season and {b} of {bn} last season.",
        "cause_record": "Cause: my stored weather is incomplete. {incomplete} of {days} days hold only {hours} of 24 hours{clock}, so the model was missing the afternoon hours.",
        "clock": " (readings from {first} to {last} h)",
        "cause_incomplete_side": "Likely cause: the record for {side} is incomplete ({incomplete} of {days} days with fewer than 20 hours), so the difference may not be real.",
        "cause_conditions": "Cause: {driver}: {a} here against {b}{where}. This accounts for about {share}% of the difference.",
        "also": "Also contributing: {driver}: {a} against {b}.",
        "means": "For reference: {label} {a} °C against {b} °C.",
        "cause_unexplained": "Cause: none of the conditions I test (heat, wet hours, rain) accounts for most of the difference; I am keeping the question open.",
        "where_sites": " {at_other}",
        "where_seasons": " last season",
        "action_record": "What I am doing: the board now downloads incomplete days again, and the next update recomputes the risk from complete days.",
        "ask": "Do you see this in the vineyard? A short reply helps me check it.",
        "ask_record": "Have you seen {disease} in the vineyard this month? A short reply helps me check the recomputed risk.",
        "study_title": "Research notebook: {month} {year}",
        "study_intro": "{site} · data {until_end} · models recomputed from the complete public Meteocat record",
        "pressure": "Disease pressure this month (days at high risk in the models):",
        "pressure_line": "• {disease}: {value} of {days} days{context}",
        "vs_previous": "{month}: {value}/{days}",
        "vs_earlier": "same days in {items}",
        "persistent": "high on nearly every day {since_month}",
        "absent": "no day this season",
        "above_all": "the highest of the {n} earlier seasons",
        "below_all": "the lowest of the {n} earlier seasons",
        "weather": "Weather this month: {items}.",
        "season": "Season {since_start} (in brackets, the same span of earlier seasons): {items}.",
        "sites": "Against {other}{distance}, since 1 April: {items}.",
        "site_item": "{disease} {a} against {b} days",
        "site_cause": "Main cause ({disease}): {driver}: {a} here against {b}.",
        "record_ok": "Weather record: complete over the last {days} days.",
        "record_minor": "Weather record: {incomplete} of the last {days} days miss some hours (longest gap {run} days); not enough to change the comparisons.",
        "anomaly": "I found an anomaly against the same days of the previous {n} seasons: this month is {items}.",
        "and": " and ",
        "record_gap": "Weather record: {incomplete} of the last {days} days hold only {hours} of 24 hours; the board is downloading them again.",
        "fields_shared": "{fields} share station {station}, so their model risk is identical. Differences between these fields can only come from your observations.",
        "none": "I do not have complete study results yet.",
    },
}

DISEASE_ORDER = ("powdery_mildew", "black_rot", "downy_mildew")
WEATHER_ORDER = ("rain", "wet_hours", "heat_days", "mean_temperature")


def at_place(language, name):
    key = lang_key(language)
    if key == "ca":
        return with_preposition(language, "a", name)
    if key == "es":
        return f"en {name}"
    return f"at {name}"


def since_month(language, day):
    key = lang_key(language)
    month = month_name(language, day)
    if key == "ca":
        return f"des d'{month}" if month[:1] in "aeiou" else f"des de {month}"
    if key == "es":
        return f"desde {month}"
    return f"since {month}"


def lang_key(language):
    key = str(language or "en").lower()[:2]
    return key if key in TEXTS else "en"


def number(value, digits=0):
    if value is None:
        return "?"
    try:
        value = float(value)
    except (TypeError, ValueError):
        return "?"
    if digits == 0 or value == int(value):
        return str(int(round(value)))
    return f"{value:.{digits}f}"


def parse_day(value):
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def month_name(language, day):
    return MONTHS[lang_key(language)][day.month - 1]


def date_text(language, value):
    day = parse_day(value)
    if day is None:
        return str(value or "?")
    key = lang_key(language)
    month = month_name(language, day)
    if key == "en":
        return f"{day.day} {month}"
    if key == "ca" and month[:1] in "aeiou":
        return f"{day.day} d'{month}"
    return f"{day.day} de {month}"


def dated(language, preposition, value):
    """A preposition with an article and a date: "des de l'1 d'abril", "fins al 28".

    Catalan writes "l'1" and "l'11" and contracts "de el" and "a el"; Spanish
    and English need no article handling.
    """
    key = lang_key(language)
    day = parse_day(value)
    text = date_text(language, value)
    if key == "ca" and day is not None:
        if day.day in (1, 11):
            return f"{preposition} l'{text}"
        return {"de": "del", "a": "al"}.get(preposition, f"{preposition} el") + f" {text}"
    if key == "es":
        return f"{preposition} el {text}"
    return f"{preposition} {text}" if preposition else text


def period_text(language, start, end):
    first, last = parse_day(start), parse_day(end)
    if first is None or last is None:
        return f"{start}-{end}"
    key = lang_key(language)
    if (first.year, first.month) == (last.year, last.month):
        month = month_name(language, last)
        if key == "en":
            return f"{first.day}-{last.day} {month} {last.year}"
        of = "d'" if key == "ca" and month[:1] in "aeiou" else "de "
        return f"{first.day}-{last.day} {of}{month} de {last.year}"
    joiner = " de " if key != "en" else " "
    return f"{date_text(language, first)} - {date_text(language, last)}{joiner}{last.year}"


def with_preposition(language, preposition, name):
    """Catalan and Spanish contract a preposition with a place's article.

    Public station names keep their article ("el Vendrell"): "de el" is "del",
    "a el" is "al".
    """
    key = lang_key(language)
    text = str(name or "?")
    lowered = text.lower()
    if key in {"ca", "es"} and lowered.startswith("el "):
        contracted = {"de": "del", "a": "al"}.get(preposition)
        if contracted:
            return f"{contracted} {text[3:]}"
    if key == "ca" and preposition == "de" and text[:1].lower() in "aeiouàèéíòóúh":
        return f"d'{text}"
    return f"{preposition} {text}"


def disease_name(language, study):
    return DISEASES[lang_key(language)].get(study, study or "?")


def of_disease(language, study):
    """"of powdery mildew" as each language says it (Catalan elides before a vowel)."""
    key = lang_key(language)
    name = disease_name(language, study)
    if key == "ca":
        return f"d'{name}" if name[:1].lower() in "aeiouàèéíòóúh" else f"de {name}"
    if key == "es":
        return f"de {name}"
    return name


# ---------------------------------------------------------------------------
# One finding, delivered when it is found
# ---------------------------------------------------------------------------

def driver_line(language, driver, first, second):
    key = lang_key(language)
    name = driver.get("name")
    label = DRIVERS[key].get(name) or driver.get("label") or name
    sides = driver.get("sides") or {}
    a = (sides.get(first) or {}).get("condition_days")
    b = (sides.get(second) or {}).get("condition_days")
    return label, a, b


def render_difference(language, site, finding, station_labels=None, station=None):
    """What was found, what caused it and what the board did: one message."""
    key = lang_key(language)
    texts = TEXTS[key]
    metrics = finding.get("metrics") or {}
    comparison = metrics.get("comparison") or "sites"
    study = metrics.get("study")
    disease = disease_name(language, study)
    sides = metrics.get("sides") or {}
    names = list(sides)
    if len(names) != 2:
        return None
    first, second = names
    a, b = sides[first], sides[second]
    other = b.get("label") or second
    parts = []
    if comparison == "record_vs_archive":
        parts.append(texts["intro_record"].format(
            site=site, of_disease=of_disease(language, study),
            period=period_text(language, a.get("start"), a.get("end")), station=station or "?",
        ))
        parts.append(texts["found_record"].format(
            outcome=OUTCOMES[key].get(study, metrics.get("label")),
            a=a.get("outcome_days"), an=a.get("days"), b=b.get("outcome_days"), bn=b.get("days"),
        ))
        title = texts["finding_title"].format(topic=texts["topic_record"].format(
            of_disease=of_disease(language, study), site=site,
        ))
    elif comparison == "seasons":
        end = parse_day(a.get("end"))
        parts.append(texts["intro_seasons"].format(
            site=site, period=period_text(language, a.get("start"), a.get("end")),
            year=(end.year - 1) if end else "?",
        ))
        parts.append(texts["found_seasons"].format(
            outcome=OUTCOMES[key].get(study, metrics.get("label")),
            a=a.get("outcome_days"), an=a.get("days"), b=b.get("outcome_days"), bn=b.get("days"),
        ))
        title = texts["finding_title"].format(topic=texts["topic_seasons"].format(
            disease=disease, site=site, month=month_name(language, end) if end else "?",
        ))
    else:
        distance = (station_labels or {}).get(other)
        parts.append(texts["intro_sites"].format(
            site=site, start=date_text(language, a.get("start")), other=other,
            distance=f" ({number(distance)} km)" if distance else "",
        ))
        parts.append(texts["found_sites"].format(
            outcome=OUTCOMES[key].get(study, metrics.get("label")),
            at_other=at_place(language, other),
            a=a.get("outcome_days"), an=a.get("days"), b=b.get("outcome_days"), bn=b.get("days"),
        ))
        title = texts["finding_title"].format(topic=texts["topic_sites"].format(
            disease=disease, site=site, other=other,
        ))
    cause = metrics.get("cause")
    completeness = metrics.get("completeness") or {}
    if cause == "incomplete_record":
        side = (metrics.get("incomplete_sides") or [first])[0]
        check = completeness.get(side) or {}
        if comparison == "record_vs_archive" and side == first:
            clock = check.get("clock_hours_on_incomplete_days")
            parts.append(texts["cause_record"].format(
                incomplete=check.get("incomplete_days"), days=check.get("days"),
                hours=number(check.get("median_hours")),
                clock=texts["clock"].format(first=f"{clock[0]:02d}", last=f"{clock[1]:02d}")
                if clock else "",
            ))
            parts.append(texts["action_record"])
        else:
            parts.append(texts["cause_incomplete_side"].format(
                side=sides.get(side, {}).get("label") or side,
                incomplete=check.get("incomplete_days"), days=check.get("days"),
            ))
    elif cause == "conditions":
        drivers = [item for item in metrics.get("drivers") or [] if item.get("sides")]
        where = texts["where_seasons"] if comparison == "seasons" else texts["where_sites"].format(
            at_other=at_place(language, other),
        )
        if drivers:
            label, x, y = driver_line(language, drivers[0], first, second)
            parts.append(texts["cause_conditions"].format(
                driver=label, a=x, b=y, where=where,
                share=number(min(100.0, 100.0 * float(drivers[0].get("explained_share") or 0))),
            ))
            for extra in drivers[1:2]:
                if float(extra.get("explained_share") or 0) >= 0.25:
                    label, x, y = driver_line(language, extra, first, second)
                    parts.append(texts["also"].format(driver=label, a=x, b=y))
        for item in metrics.get("drivers") or []:
            means = item.get("means") or {}
            label = MEAN_DRIVERS[key].get(item.get("name"))
            if label and not item.get("sides") and means.get(first) is not None \
                    and means.get(second) is not None:
                parts.append(texts["means"].format(
                    label=label, a=number(means[first], 1), b=number(means[second], 1),
                ))
                break
    else:
        parts.append(texts["cause_unexplained"])
    parts.append(
        texts["ask_record"].format(disease=disease) if comparison == "record_vs_archive"
        else texts["ask"]
    )
    return {"title": title, "message": "\n\n".join(parts)}


# ---------------------------------------------------------------------------
# The weekly research notebook
# ---------------------------------------------------------------------------

def period_context(language, metrics):
    key = lang_key(language)
    texts = TEXTS[key]
    context = []
    previous = metrics.get("previous") or {}
    if previous.get("days"):
        start = parse_day(previous.get("start"))
        context.append(texts["vs_previous"].format(
            month=month_name(language, start) if start else "?",
            value=number(previous.get("value")), days=previous.get("days"),
        ))
    earlier = [
        f"{season.get('season')}: {number(season.get('value'))}"
        for season in metrics.get("earlier_seasons") or []
        if season.get("days") and float(season.get("coverage") or 0) >= 0.8
    ]
    if earlier:
        context.append(texts["vs_earlier"].format(items=", ".join(earlier)))
    for pattern in metrics.get("patterns") or []:
        kind = pattern.get("kind")
        if kind == "persistent_high":
            since = parse_day(f"{pattern.get('since')}-01")
            context.append(texts["persistent"].format(
                since_month=since_month(language, since) if since else "?",
            ))
        elif kind == "absent_this_season":
            context.append(texts["absent"])
        elif kind == "above_all_earlier":
            context.append(texts["above_all"].format(n=pattern.get("seasons")))
        elif kind == "below_all_earlier":
            context.append(texts["below_all"].format(n=pattern.get("seasons")))
    return f" ({'; '.join(context)})" if context else ""


def weather_item(language, study, metrics):
    key = lang_key(language)
    current = metrics.get("current") or {}
    value = current.get("value")
    if value is None:
        return None
    unit = WEATHER_UNITS.get(study, "")
    digits = 1 if study in {"mean_temperature"} else 0
    text = f"{WEATHER[key].get(study, study)} {number(value, digits)}{(' ' + unit) if unit else ''}"
    previous = metrics.get("previous") or {}
    if previous.get("value") is not None and previous.get("days"):
        start = parse_day(previous.get("start"))
        text += f" ({month_name(language, start)[:3] if start else '?'} {number(previous['value'], digits)})"
    return text


def anomaly_line(language, by_study):
    """Weather beyond every earlier season on the same days, with the range."""
    key = lang_key(language)
    texts = TEXTS[key]
    items = []
    seasons = 0
    for study in WEATHER_ORDER:
        metrics = (by_study.get((study, True)) or {}).get("metrics") or {}
        for pattern in metrics.get("patterns") or []:
            direction = {"above_all_earlier": "above", "below_all_earlier": "below"}.get(
                pattern.get("kind"),
            )
            phrase = EXTREMES[key].get((study, direction)) if direction else None
            if not phrase:
                continue
            earlier = [
                season.get("value") for season in metrics.get("earlier_seasons") or []
                if season.get("value") is not None and float(season.get("coverage") or 0) >= 0.8
            ]
            if not earlier:
                continue
            digits = 1 if study == "mean_temperature" else 0
            unit = WEATHER_UNITS.get(study, "")
            unit = f" {unit}" if unit else ""
            current = (metrics.get("current") or {}).get("value")
            before = {"ca": "abans", "es": "antes", "en": "before"}[key]
            items.append(
                f"{phrase} ({number(current, digits)}{unit}; {before} "
                f"{number(min(earlier), digits)}-{number(max(earlier), digits)}{unit})"
            )
            seasons = max(seasons, int(pattern.get("seasons") or len(earlier)))
    if not items:
        return None
    joined = items[0] if len(items) == 1 else ", ".join(items[:-1]) + texts["and"] + items[-1]
    return texts["anomaly"].format(n=seasons, items=joined)


def season_so_far(language, seasonal):
    """Season-to-date totals against the same span of earlier seasons."""
    key = lang_key(language)
    texts = TEXTS[key]
    items = []
    start = None
    for study in DISEASE_ORDER + WEATHER_ORDER:
        metrics = (seasonal.get(study) or {}).get("metrics") or {}
        current = metrics.get("current") or {}
        if current.get("value") is None:
            continue
        start = start or current.get("start")
        earlier = [
            season.get("value") for season in metrics.get("earlier_seasons") or []
            if season.get("value") is not None and float(season.get("coverage") or 0) >= 0.8
        ]
        digits = 1 if study == "mean_temperature" else 0
        unit = WEATHER_UNITS.get(study, "")
        unit = f" {unit}" if unit else ""
        label = (
            disease_name(language, study) if study in DISEASE_ORDER
            else WEATHER[key].get(study, study)
        )
        text = f"{label} {number(current['value'], digits)}{unit}"
        if earlier:
            text += f" ({number(min(earlier), digits)}-{number(max(earlier), digits)}{unit})"
        items.append(text)
    if not items:
        return None
    since = {"ca": "des", "es": "desde", "en": "since"}[key]
    since_start = (
        f"des {dated(language, 'de', start)}" if key == "ca"
        else dated(language, since, start)
    )
    return texts["season"].format(since_start=since_start, items="; ".join(items))


def render_study(language, site, results, shared_fields=None, station=None,
                 station_labels=None):
    """The weekly notebook: this month, earlier periods, other sites, the record."""
    key = lang_key(language)
    texts = TEXTS[key]
    by_study = {}
    seasonal = {}
    differences = []
    completeness = None
    comparison_station = None
    for item in results:
        if item.get("analysis") == "period_comparison":
            metrics = item.get("metrics") or {}
            own = item.get("entity") == (item.get("entities") or [None])[0]
            if str(metrics.get("window") or "").startswith("season_to_date"):
                seasonal.setdefault(item.get("study"), item) if own else None
                continue
            by_study.setdefault((item.get("study"), own), item)
        elif item.get("analysis") == "explain_difference":
            differences.append(item)
        elif item.get("analysis") == "daily_completeness":
            completeness = item
    current = [by_study.get((study, True)) for study in DISEASE_ORDER]
    current = [item for item in current if item and (item.get("metrics") or {}).get("current")]
    if not current:
        return None
    first = current[0]["metrics"]
    end = parse_day((first.get("current") or {}).get("end"))
    until = {"ca": "a", "es": "hasta", "en": "through"}[key]
    until_end = (
        f"fins {dated(language, 'a', end)}" if key == "ca" else dated(language, until, end)
    ) if end else "?"
    lines = [texts["study_intro"].format(site=site, until_end=until_end)]
    pressure = [texts["pressure"]]
    for item in current:
        metrics = item["metrics"]
        now = metrics.get("current") or {}
        pressure.append(texts["pressure_line"].format(
            disease=disease_name(language, item.get("study")).capitalize(),
            value=number(now.get("value")), days=now.get("days"),
            context=period_context(language, metrics),
        ))
    lines.append("\n".join(pressure))
    anomaly = anomaly_line(language, by_study)
    if anomaly:
        lines.insert(1, anomaly)
    season_line = season_so_far(language, seasonal)
    weather = [
        weather_item(language, study, (by_study.get((study, True)) or {}).get("metrics") or {})
        for study in WEATHER_ORDER
    ]
    weather = [item for item in weather if item]
    if weather:
        lines.append(texts["weather"].format(items="; ".join(weather)))
    if season_line:
        lines.append(season_line)
    sites = [item for item in differences if item.get("comparison") == "sites"]
    if sites:
        items = []
        causes = []
        other = None
        for study in DISEASE_ORDER:
            match = next((item for item in sites if item.get("study") == study), None)
            if not match:
                continue
            metrics = match.get("metrics") or {}
            sides = metrics.get("sides") or {}
            if len(sides) != 2:
                continue
            a, b = list(sides.values())
            other = b.get("label")
            items.append(texts["site_item"].format(
                disease=disease_name(language, study),
                a=a.get("outcome_days"), b=b.get("outcome_days"),
            ))
            if match.get("verdict") == "material_unresolved" and metrics.get("cause") == "conditions":
                drivers = [d for d in metrics.get("drivers") or [] if d.get("sides")]
                if drivers:
                    names = list(sides)
                    label, x, y = driver_line(language, drivers[0], names[0], names[1])
                    causes.append(texts["site_cause"].format(
                        disease=disease_name(language, study), driver=label, a=x, b=y,
                    ))
        if items:
            distance = (station_labels or {}).get(other)
            lines.append(texts["sites"].format(
                other=other, of_other=with_preposition(language, "de", other),
                to_other=with_preposition(language, "a", other),
                distance=f" ({number(distance)} km)" if distance else "",
                items="; ".join(items),
            ) + ("\n" + "\n".join(causes) if causes else ""))
    if completeness:
        metrics = completeness.get("metrics") or {}
        if completeness.get("verdict") == "material_unresolved":
            lines.append(texts["record_gap"].format(
                incomplete=metrics.get("incomplete_days"), days=metrics.get("days"),
                hours=number(metrics.get("typical_hours_on_incomplete_days")),
            ))
        elif completeness.get("verdict") == "not_material":
            if int(metrics.get("incomplete_days") or 0):
                lines.append(texts["record_minor"].format(
                    incomplete=metrics.get("incomplete_days"), days=metrics.get("days"),
                    run=metrics.get("longest_run_days"),
                ))
            else:
                lines.append(texts["record_ok"].format(days=metrics.get("days")))
    if shared_fields and len(shared_fields) > 1:
        lines.append(texts["fields_shared"].format(
            fields=", ".join(shared_fields), station=station or "?",
        ))
    month = end or dt.date.today()
    return {
        "title": texts["study_title"].format(month=month_name(language, month), year=month.year),
        "message": "\n\n".join(lines),
    }
