"""Hand-maintained name aliases (spec Blocker 9, mapping strategy step 3).

ESPN and the NHL API disagree on short-form given names. These are NOT edge
cases — Mitch Marner is a first-round pick. Verified misses from the spec:

    ESPN               NHL API              before
    Mitch Marner       Mitchell Marner      miss
    Alex Wennberg      Alexander Wennberg   miss
    Zach Aston-Reese   Zachary Aston-Reese  miss
    Tim Stützle        Tim Stutzle          match (accents already handled)

Two mechanisms. GIVEN_NAME_EXPANSIONS is generic and covers most of the tail
by expanding the first token. NAME_ALIASES handles whole names the generic rule
cannot reach (nicknames unrelated to the legal name, hyphenation differences).

ADD TO THIS FILE whenever the unmapped-players report names someone. That
report failing the run is the mechanism that keeps this list honest.

All keys and values are already normalize_name()'d — lowercase, unaccented,
hyphens folded to spaces (Task 13 fix round 1: normalize_name now folds
hyphens too, so an entry keyed with a literal '-' would silently stop
matching — e.g. the "zach aston-reese" entry below was re-keyed without its
hyphen for exactly this reason, even though the generic given-name rule
above now reaches the same result on its own; kept as an explicit,
self-documenting safety net rather than deleted).
"""

# Short given name -> long given name. Applied to the FIRST token only.
GIVEN_NAME_EXPANSIONS: dict[str, str] = {
    "alex": "alexander",
    "cam": "cameron",
    "chris": "christopher",
    "dan": "daniel",
    "danny": "daniel",
    "dave": "david",
    "gabe": "gabriel",
    "greg": "gregory",
    "jake": "jacob",
    "jamie": "jamieson",
    "jeff": "jeffrey",
    "joe": "joseph",
    "josh": "joshua",
    "matt": "matthew",
    "max": "maxime",
    "mike": "michael",
    "mitch": "mitchell",
    "nate": "nathan",
    "nick": "nicholas",
    "pat": "patrick",
    "phil": "philip",
    "rob": "robert",
    "sam": "samuel",
    "steve": "steven",
    "tony": "anthony",
    "vinnie": "vincent",
    "will": "william",
    "zach": "zachary",
}

# Whole-name overrides the generic rule cannot derive. normalized -> normalized.
NAME_ALIASES: dict[str, str] = {
    "mitch marner": "mitchell marner",
    "alex wennberg": "alexander wennberg",
    "zach aston reese": "zachary aston reese",
    "alex debrincat": "alexander debrincat",
    "tony deangelo": "anthony deangelo",
    "j.t. miller": "jt miller",
    "t.j. oshie": "tj oshie",
    "k'andre miller": "kandre miller",
    # Daily Faceoff writes the VAN defenseman's full middle name; ESPN uses the
    # initial. (The forward, "Elias Pettersson", is a different real person —
    # they resolve apart by position once the names reach the same key.)
    "elias nils pettersson": "elias n. pettersson",
}
