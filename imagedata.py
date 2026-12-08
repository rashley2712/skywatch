import json
from config import atomic_write_json


class imagedata:
    def __init__(self, debug=False):
        self._filename = "test.json"
        self._imagePath = ""
        self._debug = debug
        self._json = {}

    def setFilename(self, filename):
        self._filename = filename

    def load(self):
        with open(self._filename, "rt", encoding="utf-8") as fh:
            self._json = json.load(fh)
        self.setProperties()

    def save(self):
        atomic_write_json(self._filename, self._json)

    def setProperty(self, key, value):
        self._json[key] = value
        setattr(self, key, value)

    def show(self):
        self.debugOut("<imagedata>")
        for key, val in self._json.items():
            self.debugOut(f"\t{key}: {val}")
        self.debugOut("</imagedata>")

    def getJSON(self):
        return self._json

    def setProperties(self):
        for key, val in self._json.items():
            self.debugOut(f"{key}:{val}")
            setattr(self, key, val)

    def debugOut(self, message):
        if self._debug:
            print(f"class imagedata: {message}", flush=True)
