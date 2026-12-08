import datetime
import json
import math
import ephem


class ephemeris:
    def __init__(self, cfg):
        location_name = cfg["location"]
        with open(cfg["locationFile"], "rt", encoding="utf-8") as location_file:
            location_def = json.load(location_file)

        self.locationInfo = None
        for loc in location_def.get("locations", []):
            if loc.get("name") == location_name:
                self.locationInfo = loc
                break

        if self.locationInfo is None:
            raise ValueError(f"Location '{location_name}' not found in {cfg['locationFile']}")

    def getSunMoon(self, now=None):
        obs = ephem.Observer()
        obs.lon = str(self.locationInfo["longitude"])
        obs.lat = str(self.locationInfo["latitude"])
        obs.elevation = self.locationInfo["elevation"]

        dt = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
        if dt.tzinfo is not None:
            dt_naive_utc = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        else:
            dt_naive_utc = dt

        obs.date = ephem.Date(dt_naive_utc)
        sun = ephem.Sun(obs)
        moon = ephem.Moon(obs)

        sun_alt = round(math.degrees(float(sun.alt)), 2)
        moon_alt = round(math.degrees(float(moon.alt)), 2)

        return {
            "night": sun_alt < 0,
            "sunElevation": sun_alt,
            "moonIllumination": round(float(moon.phase), 2),
            "moonElevation": moon_alt,
        }
