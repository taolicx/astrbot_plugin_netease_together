class Plain:
    def __init__(self, text=""):
        self.text = text

    def __repr__(self):
        return "Plain({!r})".format(self.text)


class Image:
    def __init__(self, file=""):
        self.file = file

    def __repr__(self):
        return "Image({!r})".format(self.file)