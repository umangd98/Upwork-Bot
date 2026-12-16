"""
countries.py — One spelling per country.

Upwork writes the same country as "United States", "USA" or "US" depending on the job, so
names are normalised before they are compared with the filter or shown.
"""

_ALIASES = {
    "United States": "us usa", "United Kingdom": "uk gb gbr",
    "Canada": "ca can", "Australia": "au aus", "New Zealand": "nz nzl", "Ireland": "ie irl",
    "United Arab Emirates": "ae are uae", "Saudi Arabia": "sa sau", "Qatar": "qa qat", "Israel": "il isr",
    "Germany": "de deu", "Austria": "at aut", "Switzerland": "ch che", "Netherlands": "nl nld",
    "Belgium": "be bel", "Luxembourg": "lu lux", "France": "fr fra", "Spain": "es esp", "Portugal": "pt prt",
    "Italy": "it ita", "Denmark": "dk dnk", "Sweden": "se swe", "Norway": "no nor", "Finland": "fi fin",
    "Iceland": "is isl", "Poland": "pl pol", "Czech Republic": "cz cze czechia", "Estonia": "ee est",
    "Latvia": "lv lva", "Lithuania": "lt ltu", "Cyprus": "cy cyp", "Malta": "mt mlt", "Greece": "gr grc",
    "Romania": "ro rou", "Singapore": "sg sgp", "Hong Kong": "hk hkg", "Japan": "jp jpn", "South Korea": "kr kor",
    "South Africa": "za zaf", "India": "in ind", "Pakistan": "pk pak", "Philippines": "ph phl",
}
_LOOKUP = {name.lower(): name for name in _ALIASES}
for _name, _codes in _ALIASES.items():
    _LOOKUP.update(dict.fromkeys(_codes.split(), _name))
_LOOKUP.update({"united states of america": "United States", "great britain": "United Kingdom",
                "the netherlands": "Netherlands"})


def normalize(name: str | None) -> str:
    text = " ".join((name or "").split())
    return _LOOKUP.get(text.lower(), text)
