import json
import os
import tempfile


def atomic_write_json(path, payload):
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "wt", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=4)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


class config:
    def __init__(self, filename="meteopi.cfg", debug=False):
        self._db = {}
        self.filename = filename
        self._debug = debug
        self._json = {}
        self._service = False

    def load(self):
        with open(self.filename, "rt", encoding="utf-8") as config_file:
            self._json = json.load(config_file)
        self.setProperties()

    def save(self):
        atomic_write_json(self.filename, self._json)

    def setProperties(self):
        for key, value in self._json.items():
            self.debugOut(f"{key}:{value}")
            setattr(self, key, value)

    def getProperties(self):
        self.debugOut("I have the following properties:")
        self._propertyList = [key for key in self.__dict__.keys() if not key.startswith("_")]
        return self._propertyList

    def debugOut(self, message):
        if self._debug:
            print(message, flush=True)
