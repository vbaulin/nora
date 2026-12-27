"""Farmer-facing language for the research engine's season studies.

The engine compares months, seasons and sites and explains differences in
domain-neutral terms. This module says the results in the grower's language:
what was found, what caused it, and what the board did about it. It renders
only what a finding's numbers support. A cause is stated as a cause when it
comes from replaying the model with one condition changed; a condition that
merely coincides is called associated; and a difference nothing accounts for is
called unexplained, never guessed at.
"""

import datetime as dt
import math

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

# A condition as a count of days the grower can check against their own notes.
# Keyed by (study, condition) where one name means different things per model.
DRIVER_COUNTS = {
    "ca": {
        "favourable_hours": "dies amb 6 hores seguides o més entre 21 i 29 °C",
        "hot_stress": "dies que arriben a 35 °C",
        "ascospore": "dies amb índex d'ascòspores de 70 o més",
        ("black_rot", "moisture"): "dies amb 10 hores humides o més",
        ("downy_mildew", "moisture"): "dies amb 2 mm de pluja o més",
    },
    "es": {
        "favourable_hours": "días con 6 horas seguidas o más entre 21 y 29 °C",
        "hot_stress": "días que llegan a 35 °C",
        "ascospore": "días con índice de ascosporas de 70 o más",
        ("black_rot", "moisture"): "días con 10 horas húmedas o más",
        ("downy_mildew", "moisture"): "días con 2 mm de lluvia o más",
    },
    "en": {
        "favourable_hours": "days with 6 or more consecutive hours at 21-29 °C",
        "hot_stress": "days reaching 35 °C",
        "ascospore": "days with an ascospore index of 70 or more",
        ("black_rot", "moisture"): "days with 10 or more wet hours",
        ("downy_mildew", "moisture"): "days with 2 mm of rain or more",
    },
}
# The same condition as the thing swapped in a replay ("with ... from here").
DRIVER_NOUNS = {
    "ca": {
        "favourable_hours": "les hores seguides entre 21 i 29 °C",
        "hot_stress": "els dies de 35 °C o més",
        "ascospore": "la humectació que compta per a les ascòspores",
        "temperature": "la temperatura",
        "moisture": "la pluja i la humitat",
    },
    "es": {
        "favourable_hours": "las horas seguidas entre 21 y 29 °C",
        "hot_stress": "los días de 35 °C o más",
        "ascospore": "la humectación que cuenta para las ascosporas",
        "temperature": "la temperatura",
        "moisture": "la lluvia y la humedad",
    },
    "en": {
        "favourable_hours": "the consecutive hours at 21-29 °C",
        "hot_stress": "the days at 35 °C or above",
        "ascospore": "the wetness that counts for ascospores",
        "temperature": "the temperature",
        "moisture": "the rain and humidity",
    },
}
# Things the grower told the board that the weather-only recomputation ignores.
KNOWN_EVENTS = {
    "ca": {"treatment": "tractaments registrats",
           "leaf_wetness_confirmation": "observacions d'humectació confirmades"},
    "es": {"treatment": "tratamientos registrados",
           "leaf_wetness_confirmation": "observaciones de humectación confirmadas"},
    "en": {"treatment": "recorded treatments",
           "leaf_wetness_confirmation": "confirmed leaf-wetness observations"},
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
        "topic_record_low": "el risc {of_disease} a {site} estava subestimat",
        "topic_record_high": "el risc {of_disease} a {site} estava sobreestimat",
        "topic_sites": "{disease}, {site} davant {of_other}",
        "topic_seasons": "{disease} a {site}, aquesta temporada davant de l'anterior",
        "intro_record": "{site}: he comparat el meu registre {of_disease} ({period}) amb el mateix model recalculat amb el registre públic complet de l'estació {station} (Meteocat).",
        "intro_sites": "{site}: he comparat aquesta temporada ({since_start}) amb {other}{distance}, amb els mateixos models i el temps públic de cada estació.",
        "intro_seasons": "{site}: he comparat aquesta temporada ({period}) amb els mateixos dies de {year}, amb el mateix model i el temps públic de l'estació.",
        "found_record": "Què he trobat: {outcome}: el meu registre en mostra {a} de {an}; el registre complet en dona {b} de {bn}.",
        "found_sites": "Què he trobat: {outcome}: {a} de {an} dies aquí i {b} de {bn} {at_other}.",
        "found_seasons": "Què he trobat: {outcome}: {a} de {an} dies enguany i {b} de {bn} l'any passat.",
        "found_months": "Què he trobat: {outcome} per mesos ({here} / {there}): {items}. Total: {a} / {b}.",
        "here_sites": "aquí", "there_sites": "allà",
        "here_seasons": "enguany", "there_seasons": "l'any passat",
        "cause_record": "Causa: el temps que tinc desat és incomplet. {incomplete} de {days} dies només tenen {hours} de 24 hores{clock}, i el model només ha vist una part de cada dia.",
        "clock": " (lectures de {first} a {last} h)",
        "cause_incomplete_side": "Causa probable: el registre de {side} és incomplet ({incomplete} de {days} dies amb menys de 20 hores), de manera que la diferència pot no ser real.",
        "cause_known": "Causa probable: hi ha {events} en aquest període. El recàlcul només fa servir el temps i no els té en compte.",
        "also_known": "També hi ha {events} en aquest període, que el recàlcul no té en compte.",
        "cause_prefix": "Causa: ",
        "replay_sites": "si recalculo l'altra estació amb {driver} d'aquí, en surten {cf} dies en lloc de {b}: explica {share}",
        "replay_seasons": "si recalculo l'any passat amb {driver} d'enguany, en surten {cf} dies en lloc de {b}: explica {share}",
        "counts": " ({label}: {x} {here} i {y} {there})",
        "also_replay": "També: {driver} ({share}%).",
        "same_day": "{label}: {x} {here} i {y} {there}; hi està associat i explicaria {share}",
        "share_part": "aproximadament el {share}% de la diferència",
        "share_all": "pràcticament tota la diferència",
        "unexplained": "cap de les condicions que comprovo no explica la major part de la diferència; mantinc la pregunta oberta",
        "period_line": "{month} ({a} / {b}): {text}.",
        "method": "Com ho sé: torno a executar el model canviant una sola condició cada vegada.",
        "means": "Referència: {label} {a} °C davant de {b} °C.",
        "action_record": "Què faig: el tauler torna a descarregar els dies incomplets i la propera actualització recalcula el risc amb dies complets.",
        "ask": "Ho veieu a la vinya? Una resposta breu m'ajuda a contrastar-ho.",
        "ask_record": "Heu vist {disease} a la vinya aquest mes? Una resposta breu m'ajuda a contrastar el risc recalculat.",
        "study_title": "Quadern de recerca: {month} {year}",
        "study_intro": "{site} · dades {until_end} · models recalculats amb el registre públic complet de Meteocat",
        "pressure": "Pressió de malalties aquest mes (dies de risc alt als models, segons el temps; no compta els tractaments):",
        "pressure_line": "• {disease}: {value} de {days} dies{context}",
        "vs_previous": "{month}: {value}/{days}",
        "vs_earlier": "mateixos dies de {items}",
        "persistent": "alt gairebé cada dia {since_month}",
        "absent": "cap dia aquesta temporada",
        "above_all": "el més alt de les {n} temporades anteriors",
        "below_all": "el més baix de les {n} temporades anteriors",
        "weather": "Temps aquest mes: {items}.",
        "season": "Temporada {since_start} (entre parèntesis, el mateix tram de les temporades anteriors): {items}.",
        "sites": "Davant {of_other}{distance}, {since_start}: {items}.",
        "site_item": "{disease} {a} davant de {b} dies",
        "months_sites": "{disease} per mesos (aquí / allà): {items}.",
        "months_seasons": "Davant de la temporada passada, {disease} per mesos (enguany / l'any passat): {items}.",
        "record_ok": "Registre del temps: complet els darrers {days} dies.",
        "record_minor": "Registre del temps: a {incomplete} dels darrers {days} dies hi falten hores (tram més llarg: {run} dies); no canvia les comparacions.",
        "record_gap": "Registre del temps: {incomplete} dels darrers {days} dies només tenen {hours} de 24 hores; el tauler els torna a descarregar.",
        "anomaly": "He trobat una anomalia respecte dels mateixos dies de les {n} temporades anteriors: aquest mes és {items}.",
        "beyond": "Fora del rang de les {n} temporades anteriors (són poques per parlar d'anomalia): aquest mes és {items}.",
        "before": "abans",
        "and": " i ",
        "fields_shared": "{fields} comparteixen l'estació {station}: el risc dels models és idèntic. Les diferències entre camps només poden venir de les vostres observacions.",
    },
    "es": {
        "finding_title": "Hallazgo de investigación: {topic}",
        "topic_record_low": "el riesgo {of_disease} en {site} estaba subestimado",
        "topic_record_high": "el riesgo {of_disease} en {site} estaba sobreestimado",
        "topic_sites": "{disease}, {site} frente {to_other}",
        "topic_seasons": "{disease} en {site}, esta temporada frente a la anterior",
        "intro_record": "{site}: he comparado mi registro {of_disease} ({period}) con el mismo modelo recalculado con el registro público completo de la estación {station} (Meteocat).",
        "intro_sites": "{site}: he comparado esta temporada ({since_start}) con {other}{distance}, con los mismos modelos y el tiempo público de cada estación.",
        "intro_seasons": "{site}: he comparado esta temporada ({period}) con los mismos días de {year}, con el mismo modelo y el tiempo público de la estación.",
        "found_record": "Qué he encontrado: {outcome}: mi registro muestra {a} de {an}; el registro completo da {b} de {bn}.",
        "found_sites": "Qué he encontrado: {outcome}: {a} de {an} días aquí y {b} de {bn} {at_other}.",
        "found_seasons": "Qué he encontrado: {outcome}: {a} de {an} días este año y {b} de {bn} el año pasado.",
        "found_months": "Qué he encontrado: {outcome} por meses ({here} / {there}): {items}. Total: {a} / {b}.",
        "here_sites": "aquí", "there_sites": "allí",
        "here_seasons": "este año", "there_seasons": "el año pasado",
        "cause_record": "Causa: el tiempo que tengo guardado está incompleto. {incomplete} de {days} días solo tienen {hours} de 24 horas{clock}, y el modelo solo ha visto una parte de cada día.",
        "clock": " (lecturas de {first} a {last} h)",
        "cause_incomplete_side": "Causa probable: el registro de {side} está incompleto ({incomplete} de {days} días con menos de 20 horas), así que la diferencia puede no ser real.",
        "cause_known": "Causa probable: hay {events} en este periodo. El recálculo solo usa el tiempo y no los tiene en cuenta.",
        "also_known": "También hay {events} en este periodo, que el recálculo no tiene en cuenta.",
        "cause_prefix": "Causa: ",
        "replay_sites": "si recalculo la otra estación con {driver} de aquí, salen {cf} días en lugar de {b}: explica {share}",
        "replay_seasons": "si recalculo el año pasado con {driver} de este año, salen {cf} días en lugar de {b}: explica {share}",
        "counts": " ({label}: {x} {here} y {y} {there})",
        "also_replay": "También: {driver} ({share}%).",
        "same_day": "{label}: {x} {here} y {y} {there}; está asociado y explicaría {share}",
        "share_part": "aproximadamente el {share}% de la diferencia",
        "share_all": "prácticamente toda la diferencia",
        "unexplained": "ninguna de las condiciones que compruebo explica la mayor parte de la diferencia; mantengo la pregunta abierta",
        "period_line": "{month} ({a} / {b}): {text}.",
        "method": "Cómo lo sé: vuelvo a ejecutar el modelo cambiando una sola condición cada vez.",
        "means": "Referencia: {label} {a} °C frente a {b} °C.",
        "action_record": "Qué hago: el tablero vuelve a descargar los días incompletos y la próxima actualización recalcula el riesgo con días completos.",
        "ask": "¿Lo ve en la viña? Una respuesta breve me ayuda a contrastarlo.",
        "ask_record": "¿Ha visto {disease} en la viña este mes? Una respuesta breve me ayuda a contrastar el riesgo recalculado.",
        "study_title": "Cuaderno de investigación: {month} {year}",
        "study_intro": "{site} · datos {until_end} · modelos recalculados con el registro público completo de Meteocat",
        "pressure": "Presión de enfermedades este mes (días de riesgo alto en los modelos, según el tiempo; no cuenta los tratamientos):",
        "pressure_line": "• {disease}: {value} de {days} días{context}",
        "vs_previous": "{month}: {value}/{days}",
        "vs_earlier": "mismos días de {items}",
        "persistent": "alto casi cada día {since_month}",
        "absent": "ningún día esta temporada",
        "above_all": "el más alto de las {n} temporadas anteriores",
        "below_all": "el más bajo de las {n} temporadas anteriores",
        "weather": "Tiempo este mes: {items}.",
        "season": "Temporada {since_start} (entre paréntesis, el mismo tramo de las temporadas anteriores): {items}.",
        "sites": "Frente {to_other}{distance}, {since_start}: {items}.",
        "site_item": "{disease} {a} frente a {b} días",
        "months_sites": "{disease} por meses (aquí / allí): {items}.",
        "months_seasons": "Frente a la temporada pasada, {disease} por meses (este año / el año pasado): {items}.",
        "record_ok": "Registro del tiempo: completo los últimos {days} días.",
        "record_minor": "Registro del tiempo: en {incomplete} de los últimos {days} días faltan horas (tramo más largo: {run} días); no cambia las comparaciones.",
        "record_gap": "Registro del tiempo: {incomplete} de los últimos {days} días solo tienen {hours} de 24 horas; el tablero los vuelve a descargar.",
        "anomaly": "He encontrado una anomalía frente a los mismos días de las {n} temporadas anteriores: este mes es {items}.",
        "beyond": "Fuera del rango de las {n} temporadas anteriores (son pocas para hablar de anomalía): este mes es {items}.",
        "before": "antes",
        "and": " y ",
        "fields_shared": "{fields} comparten la estación {station}: el riesgo de los modelos es idéntico. Las diferencias entre campos solo pueden venir de sus observaciones.",
    },
    "en": {
        "finding_title": "Research finding: {topic}",
        "topic_record_low": "{of_disease} risk at {site} was underestimated",
        "topic_record_high": "{of_disease} risk at {site} was overestimated",
        "topic_sites": "{disease}, {site} against {other}",
        "topic_seasons": "{disease} at {site}, this season against the last one",
        "intro_record": "{site}: I compared my {of_disease} record ({period}) with the same model recomputed from the complete public record of station {station} (Meteocat).",
        "intro_sites": "{site}: I compared this season ({since_start}) with {other}{distance}, using the same models on each station's public weather.",
        "intro_seasons": "{site}: I compared this season ({period}) with the same days of {year}, using the same model on the station's public weather.",
        "found_record": "What I found: {outcome}: my record shows {a} of {an}; the complete record gives {b} of {bn}.",
        "found_sites": "What I found: {outcome}: {a} of {an} days here and {b} of {bn} {at_other}.",
        "found_seasons": "What I found: {outcome}: {a} of {an} days this season and {b} of {bn} last season.",
        "found_months": "What I found: {outcome} by month ({here} / {there}): {items}. Total: {a} / {b}.",
        "here_sites": "here", "there_sites": "there",
        "here_seasons": "this season", "there_seasons": "last season",
        "cause_record": "Cause: my stored weather is incomplete. {incomplete} of {days} days hold only {hours} of 24 hours{clock}, so the model saw only part of each day.",
        "clock": " (readings from {first} to {last} h)",
        "cause_incomplete_side": "Likely cause: the record for {side} is incomplete ({incomplete} of {days} days with fewer than 20 hours), so the difference may not be real.",
        "cause_known": "Likely cause: there are {events} in this period. The recomputation uses weather alone and does not include them.",
        "also_known": "There are also {events} in this period, which the recomputation does not include.",
        "cause_prefix": "Cause: ",
        "replay_sites": "recomputing the other station with {driver} from here gives {cf} days instead of {b}: that accounts for {share}",
        "replay_seasons": "recomputing last season with {driver} from this season gives {cf} days instead of {b}: that accounts for {share}",
        "counts": " ({label}: {x} {here} and {y} {there})",
        "also_replay": "Also: {driver} ({share}%).",
        "same_day": "{label}: {x} {here} and {y} {there}; it is associated and would account for {share}",
        "share_part": "about {share}% of the difference",
        "share_all": "practically all of the difference",
        "unexplained": "none of the conditions I test accounts for most of the difference; I am keeping the question open",
        "period_line": "{month} ({a} / {b}): {text}.",
        "method": "How I know: I run the model again changing one condition at a time.",
        "means": "For reference: {label} {a} °C against {b} °C.",
        "action_record": "What I am doing: the board now downloads incomplete days again, and the next update recomputes the risk from complete days.",
        "ask": "Do you see this in the vineyard? A short reply helps me check it.",
        "ask_record": "Have you seen {disease} in the vineyard this month? A short reply helps me check the recomputed risk.",
        "study_title": "Research notebook: {month} {year}",
        "study_intro": "{site} · data {until_end} · models recomputed from the complete public Meteocat record",
        "pressure": "Disease pressure this month (days at high risk in the models, from weather alone; treatments are not counted):",
        "pressure_line": "• {disease}: {value} of {days} days{context}",
        "vs_previous": "{month}: {value}/{days}",
        "vs_earlier": "same days in {items}",
        "persistent": "high on nearly every day {since_month}",
        "absent": "no day this season",
        "above_all": "the highest of the {n} earlier seasons",
        "below_all": "the lowest of the {n} earlier seasons",
        "weather": "Weather this month: {items}.",
        "season": "Season {since_start} (in brackets, the same span of earlier seasons): {items}.",
        "sites": "Against {other}{distance}, {since_start}: {items}.",
        "site_item": "{disease} {a} against {b} days",
        "months_sites": "{disease} by month (here / there): {items}.",
        "months_seasons": "Against last season, {disease} by month (this season / last season): {items}.",
        "record_ok": "Weather record: complete over the last {days} days.",
        "record_minor": "Weather record: {incomplete} of the last {days} days miss some hours (longest gap {run} days); not enough to change the comparisons.",
        "record_gap": "Weather record: {incomplete} of the last {days} days hold only {hours} of 24 hours; the board is downloading them again.",
        "anomaly": "I found an anomaly against the same days of the previous {n} seasons: this month is {items}.",
        "beyond": "Outside the range of the previous {n} seasons (too few to call it an anomaly): this month is {items}.",
        "before": "before",
        "and": " and ",
        "fields_shared": "{fields} share station {station}, so their model risk is identical. Differences between these fields can only come from your observations.",
    },
}

DISEASE_ORDER = ("powdery_mildew", "black_rot", "downy_mildew")
WEATHER_ORDER = ("rain", "wet_hours", "heat_days", "mean_temperature")
MAX_CAUSE_PERIODS = 3
# "The highest of the earlier seasons" says something from three seasons up.
MIN_RANGE_SEASONS = 3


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
    if not math.isfinite(value):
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


def since_date(language, value):
    key = lang_key(language)
    if key == "ca":
        return f"des {dated(language, 'de', value)}"
    return dated(language, "desde" if key == "es" else "since", value)


def until_date(language, value):
    key = lang_key(language)
    if key == "ca":
        return f"fins {dated(language, 'a', value)}"
    return dated(language, "hasta" if key == "es" else "through", value)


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


def _share(value):
    try:
        number_value = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return number_value if math.isfinite(number_value) else 0.0


def percent(share):
    return number(max(0.0, min(100.0, 100.0 * _share(share))))


def share_text(language, share):
    """"about 60% of the difference", or "practically all of it" from 95% up."""
    texts = TEXTS[lang_key(language)]
    if _share(share) >= 0.95:
        return texts["share_all"]
    return texts["share_part"].format(share=percent(share))


def value_range(values, digits, unit):
    numbers = []
    for value in values or []:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(parsed):
            numbers.append(parsed)
    if not numbers:
        return "?"
    low, high = number(min(numbers), digits), number(max(numbers), digits)
    return f"{low}{unit}" if low == high else f"{low}-{high}{unit}"


def join_items(language, items):
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + TEXTS[lang_key(language)]["and"] + items[-1]


# ---------------------------------------------------------------------------
# Causes
# ---------------------------------------------------------------------------

def count_label(language, study, driver):
    table = DRIVER_COUNTS[lang_key(language)]
    name = driver.get("name")
    return table.get((study, name)) or table.get(name)


def cause_text(language, comparison, study, drivers, names, second_days):
    """One sentence for the cause of a gap, or ``None`` when nothing explains it.

    ``drivers`` are the engine's attributions, best first. A replay is stated
    as what the model gives with the condition swapped; a same-day association
    is named as an association.
    """
    key = lang_key(language)
    texts = TEXTS[key]
    kind = "seasons" if comparison == "seasons" else "sites"
    here, there = texts[f"here_{kind}"], texts[f"there_{kind}"]
    first, second = names
    leading = drivers[0] if drivers else None
    if not leading or _share(leading.get("explained_share")) < 0.5:
        return None
    sides = leading.get("sides") or {}
    x = (sides.get(first) or {}).get("condition_days")
    y = (sides.get(second) or {}).get("condition_days")
    label = count_label(language, study, leading)
    if leading.get("method") == "replay":
        noun = DRIVER_NOUNS[key].get(leading.get("name")) or leading.get("label") or "?"
        text = texts[f"replay_{kind}"].format(
            driver=noun, cf=leading.get("counterfactual_days"), b=second_days,
            share=share_text(language, leading.get("explained_share")),
        )
        if label and x is not None and y is not None:
            text += texts["counts"].format(label=label, x=x, y=y, here=here, there=there)
        return text
    if x is None or y is None:
        return None
    return texts["same_day"].format(
        label=label or leading.get("label") or leading.get("name"), x=x, y=y,
        here=here, there=there, share=share_text(language, leading.get("explained_share")),
    )


def secondary_cause(language, drivers):
    """A second replayed condition that closes at least a quarter of the gap."""
    key = lang_key(language)
    for extra in (drivers or [])[1:2]:
        if extra.get("method") == "replay" and _share(extra.get("explained_share")) >= 0.25:
            noun = DRIVER_NOUNS[key].get(extra.get("name"))
            if noun:
                return TEXTS[key]["also_replay"].format(
                    driver=noun, share=percent(extra.get("explained_share")),
                )
    return None


def month_items(language, periods, names, short=False):
    items = []
    for period in periods:
        day = parse_day(f"{period.get('period')}-01")
        if day is None:
            continue
        month = month_name(language, day)
        sides = period.get("sides") or {}
        a = (sides.get(names[0]) or {}).get("outcome_days")
        b = (sides.get(names[1]) or {}).get("outcome_days")
        items.append(f"{month[:3] if short else month} {number(a)}/{number(b)}")
    return items


def period_causes(language, comparison, study, metrics, names):
    """Cause lines for the months that differ most, largest gap first."""
    key = lang_key(language)
    texts = TEXTS[key]
    lines = []
    replayed = False
    def gap(period):
        try:
            value = float(period.get("gap_days") or 0.0)
        except (TypeError, ValueError):
            return 0.0
        return abs(value) if math.isfinite(value) else 0.0

    material = [period for period in metrics.get("periods") or [] if period.get("material")]
    material.sort(key=gap, reverse=True)
    for period in material[:MAX_CAUSE_PERIODS]:
        day = parse_day(f"{period.get('period')}-01")
        sides = period.get("sides") or {}
        a = (sides.get(names[0]) or {}).get("outcome_days")
        b = (sides.get(names[1]) or {}).get("outcome_days")
        drivers = period.get("drivers") or []
        text = cause_text(language, comparison, study, drivers, names, b)
        if text and drivers[0].get("method") == "replay":
            replayed = True
        line = texts["period_line"].format(
            month=month_name(language, day).capitalize() if day else "?",
            a=number(a), b=number(b), text=text or texts["unexplained"],
        )
        extra = secondary_cause(language, drivers) if text else None
        lines.append(f"{line} {extra}" if extra else line)
    return lines, replayed


def known_events_text(language, metrics):
    key = lang_key(language)
    items = []
    for event in metrics.get("known_events") or []:
        label = KNOWN_EVENTS[key].get(event.get("name")) or event.get("label") or event.get("name")
        items.append(f"{event.get('count')} {label}")
    return join_items(language, items) if items else None


# ---------------------------------------------------------------------------
# One finding, delivered when it is found
# ---------------------------------------------------------------------------

def render_difference(language, site, finding, station_labels=None, station=None):
    """What was found, what caused it and what the board did: one message."""
    key = lang_key(language)
    texts = TEXTS[key]
    metrics = finding.get("metrics") or {}
    comparison = metrics.get("comparison") or "sites"
    study = metrics.get("study")
    disease = disease_name(language, study)
    outcome = OUTCOMES[key].get(study, metrics.get("label"))
    sides = metrics.get("sides") or {}
    names = list(sides)
    if len(names) != 2:
        return None
    first, second = names
    a, b = sides[first], sides[second]
    other = b.get("label") or second
    cause = metrics.get("cause")
    completeness = metrics.get("completeness") or {}
    events = known_events_text(language, metrics)
    parts = []
    if comparison == "record_vs_archive":
        low = int(a.get("outcome_days") or 0) <= int(b.get("outcome_days") or 0)
        title = texts["finding_title"].format(topic=texts[
            "topic_record_low" if low else "topic_record_high"
        ].format(of_disease=of_disease(language, study), site=site))
        parts.append(texts["intro_record"].format(
            site=site, of_disease=of_disease(language, study),
            period=period_text(language, a.get("start"), a.get("end")), station=station or "?",
        ))
        parts.append(texts["found_record"].format(
            outcome=outcome, a=a.get("outcome_days"), an=a.get("days"),
            b=b.get("outcome_days"), bn=b.get("days"),
        ))
        if cause == "incomplete_record":
            side = (metrics.get("incomplete_sides") or [first])[0]
            check = completeness.get(side) or {}
            if side == first:
                clock = check.get("clock_hours_on_incomplete_days")
                parts.append(texts["cause_record"].format(
                    incomplete=check.get("incomplete_days"), days=check.get("days"),
                    hours=number(check.get("median_hours")),
                    clock=texts["clock"].format(first=f"{clock[0]:02d}", last=f"{clock[1]:02d}")
                    if clock else "",
                ))
                if events:
                    parts.append(texts["also_known"].format(events=events))
                parts.append(texts["action_record"])
            else:
                parts.append(texts["cause_incomplete_side"].format(
                    side=sides.get(side, {}).get("label") or side,
                    incomplete=check.get("incomplete_days"), days=check.get("days"),
                ))
        elif cause == "known_events" and events:
            parts.append(texts["cause_known"].format(events=events))
        else:
            parts.append(texts["cause_prefix"] + texts["unexplained"] + ".")
        parts.append(texts["ask_record"].format(disease=disease))
        return {"title": title, "message": "\n\n".join(parts)}

    kind = "seasons" if comparison == "seasons" else "sites"
    if kind == "seasons":
        end = parse_day(a.get("end"))
        title = texts["finding_title"].format(topic=texts["topic_seasons"].format(
            disease=disease, site=site,
        ))
        parts.append(texts["intro_seasons"].format(
            site=site, period=period_text(language, a.get("start"), a.get("end")),
            year=(end.year - 1) if end else "?",
        ))
        there = texts["there_seasons"]
    else:
        distance = (station_labels or {}).get(other)
        title = texts["finding_title"].format(topic=texts["topic_sites"].format(
            disease=disease, site=site, other=other,
            of_other=with_preposition(language, "de", other),
            to_other=with_preposition(language, "a", other),
        ))
        parts.append(texts["intro_sites"].format(
            site=site, since_start=since_date(language, a.get("start")), other=other,
            distance=f" ({number(distance)} km)" if distance else "",
        ))
        there = other
    periods = metrics.get("periods") or []
    if periods:
        parts.append(texts["found_months"].format(
            outcome=outcome, here=texts[f"here_{kind}"], there=there,
            items="; ".join(month_items(language, periods, names)),
            a=a.get("outcome_days"), b=b.get("outcome_days"),
        ))
    else:
        parts.append(texts[f"found_{kind}"].format(
            outcome=outcome, at_other=at_place(language, other),
            a=a.get("outcome_days"), an=a.get("days"),
            b=b.get("outcome_days"), bn=b.get("days"),
        ))
    replayed = False
    if cause == "incomplete_record":
        side = (metrics.get("incomplete_sides") or [first])[0]
        check = completeness.get(side) or {}
        parts.append(texts["cause_incomplete_side"].format(
            side=sides.get(side, {}).get("label") or side,
            incomplete=check.get("incomplete_days"), days=check.get("days"),
        ))
    else:
        lines, replayed = period_causes(language, comparison, study, metrics, names)
        if lines:
            parts.append("\n".join(lines))
        else:
            drivers = metrics.get("drivers") or []
            text = cause_text(language, comparison, study, drivers, names, b.get("outcome_days"))
            replayed = bool(text and drivers and drivers[0].get("method") == "replay")
            sentence = texts["cause_prefix"] + (text or texts["unexplained"]) + "."
            extra = secondary_cause(language, drivers) if text else None
            parts.append(f"{sentence} {extra}" if extra else sentence)
    if replayed:
        parts.append(texts["method"])
    parts.append(texts["ask"])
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
        for season in (metrics.get("earlier_seasons") or [])[:4]
        if season.get("days") and _share(season.get("coverage")) >= 0.8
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
        elif kind == "above_all_earlier" and int(pattern.get("seasons") or 0) >= MIN_RANGE_SEASONS:
            context.append(texts["above_all"].format(n=pattern.get("seasons")))
        elif kind == "below_all_earlier" and int(pattern.get("seasons") or 0) >= MIN_RANGE_SEASONS:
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


def extreme_lines(language, by_study):
    """Weather beyond every earlier season on the same days.

    Against enough seasons, and far enough outside them, the engine calls a
    value an anomaly and so does the notebook. Against a few seasons it is only
    the highest or lowest of those, and is reported as exactly that.
    """
    key = lang_key(language)
    texts = TEXTS[key]
    anomalies, beyond = [], []
    counts = {"anomaly": 0, "beyond": 0}
    for study in WEATHER_ORDER:
        metrics = (by_study.get((study, True)) or {}).get("metrics") or {}
        patterns = {pattern.get("kind"): pattern for pattern in metrics.get("patterns") or []}
        anomaly = patterns.get("anomaly")
        direction = (anomaly or {}).get("direction") or (
            "above" if "above_all_earlier" in patterns
            else "below" if "below_all_earlier" in patterns else None
        )
        phrase = EXTREMES[key].get((study, direction)) if direction else None
        earlier = [
            season.get("value") for season in metrics.get("earlier_seasons") or []
            if season.get("value") is not None and _share(season.get("coverage")) >= 0.8
        ]
        if not phrase or len(earlier) < MIN_RANGE_SEASONS:
            continue
        digits = 1 if study == "mean_temperature" else 0
        unit = WEATHER_UNITS.get(study, "")
        unit = f" {unit}" if unit else ""
        current = (metrics.get("current") or {}).get("value")
        item = (
            f"{phrase} ({number(current, digits)}{unit}; {texts['before']} "
            f"{value_range(earlier, digits, unit)})"
        )
        group = "anomaly" if anomaly else "beyond"
        (anomalies if anomaly else beyond).append(item)
        counts[group] = max(counts[group], len(earlier))
    lines = []
    if anomalies:
        lines.append(texts["anomaly"].format(
            n=counts["anomaly"], items=join_items(language, anomalies),
        ))
    if beyond:
        lines.append(texts["beyond"].format(
            n=counts["beyond"], items=join_items(language, beyond),
        ))
    return lines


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
            if season.get("value") is not None and _share(season.get("coverage")) >= 0.8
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
            text += f" ({value_range(earlier, digits, unit)})"
        items.append(text)
    if not items:
        return None
    return texts["season"].format(since_start=since_date(language, start), items="; ".join(items))


def comparison_lines(language, differences, comparison, station_labels=None):
    """Season totals against the other side, then the months that differ."""
    key = lang_key(language)
    texts = TEXTS[key]
    matching = [item for item in differences if item.get("comparison") == comparison]
    totals = []
    details = []
    other = None
    start = None
    for study in DISEASE_ORDER:
        match = next((item for item in matching if item.get("study") == study), None)
        metrics = (match or {}).get("metrics") or {}
        sides = metrics.get("sides") or {}
        if len(sides) != 2:
            continue
        names = list(sides)
        a, b = sides[names[0]], sides[names[1]]
        other = b.get("label")
        start = start or a.get("start")
        totals.append(texts["site_item"].format(
            disease=disease_name(language, study),
            a=a.get("outcome_days"), b=b.get("outcome_days"),
        ))
        if match.get("verdict") != "material_unresolved" or not metrics.get("material_periods"):
            continue
        if metrics.get("cause") == "incomplete_record":
            continue
        months = "; ".join(month_items(language, metrics.get("periods") or [], names, short=True))
        name = disease_name(language, study)
        details.append(texts[f"months_{comparison}"].format(
            disease=name.capitalize() if comparison == "sites" else name, items=months,
        ))
        lines, _ = period_causes(language, comparison, study, metrics, names)
        details.extend(lines[:1])
    blocks = []
    if comparison == "sites" and totals:
        distance = (station_labels or {}).get(other)
        blocks.append(texts["sites"].format(
            other=other, of_other=with_preposition(language, "de", other),
            to_other=with_preposition(language, "a", other),
            distance=f" ({number(distance)} km)" if distance else "",
            since_start=since_date(language, start), items="; ".join(totals),
        ))
    blocks.extend(details)
    return "\n".join(blocks) if blocks else None


def render_study(language, site, results, shared_fields=None, station=None,
                 station_labels=None):
    """The weekly notebook: this month, earlier periods, other sites, the record."""
    key = lang_key(language)
    texts = TEXTS[key]
    by_study = {}
    seasonal = {}
    differences = []
    completeness = None
    for item in results:
        if item.get("analysis") == "period_comparison":
            metrics = item.get("metrics") or {}
            own = item.get("entity") == (item.get("entities") or [None])[0]
            if str(metrics.get("window") or "").startswith("season_to_date"):
                if own:
                    seasonal.setdefault(item.get("study"), item)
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
    lines = [texts["study_intro"].format(
        site=site, until_end=until_date(language, end) if end else "?",
    )]
    lines.extend(extreme_lines(language, by_study))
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
    weather = [
        weather_item(language, study, (by_study.get((study, True)) or {}).get("metrics") or {})
        for study in WEATHER_ORDER
    ]
    weather = [item for item in weather if item]
    if weather:
        lines.append(texts["weather"].format(items="; ".join(weather)))
    season_line = season_so_far(language, seasonal)
    if season_line:
        lines.append(season_line)
    for comparison in ("sites", "seasons"):
        block = comparison_lines(language, differences, comparison, station_labels)
        if block:
            lines.append(block)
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
        # The last day of data the notebook describes: a notebook is news only
        # when this has moved on since the one before it.
        "data_end": end.isoformat() if end else None,
    }
