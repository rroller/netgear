"""Parse WAC104 CGI forms without executing JavaScript or changing defaults."""

from html.parser import HTMLParser


class Forms(HTMLParser):
    """Keep form fields and rebuild successful controls from hidden UI state."""

    def __init__(self, document):
        super().__init__(convert_charrefs=True)
        self.forms = []
        self._form = None
        self._select = None
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self._form = {
                "action": attrs.get("action", ""),
                "fields": {},
                "controls": [],
                "closed": False,
            }
            self.forms.append(self._form)
        elif self._form is not None:
            if tag == "input" and attrs.get("name"):
                control = {**attrs, "type": attrs.get("type", "text").lower()}
                self._form["controls"].append(control)
                if control["type"] not in (
                    "button",
                    "submit",
                    "reset",
                    "file",
                    "checkbox",
                    "radio",
                ):
                    self._form["fields"][attrs["name"]] = attrs.get("value", "")
            elif tag == "select" and attrs.get("name"):
                self._select = {**attrs, "type": "select", "options": []}
                self._form["controls"].append(self._select)
            elif tag == "option" and self._select is not None:
                self._select["options"].append(attrs)

    def handle_endtag(self, tag):
        if tag == "form" and self._form is not None:
            self._form["closed"] = True
            self._form = None
        elif tag == "select":
            self._select = None

    def select(self, required):
        """Select a complete form with required fields, without merging forms."""
        matches = [
            form
            for form in self.forms
            if form["closed"] and required <= form["fields"].keys()
        ]
        if len(matches) != 1:
            raise ValueError("WAC104 control form is missing or ambiguous")
        form = matches[0]
        fields = dict(form["fields"])
        for control in form["controls"]:
            name, kind = control["name"], control["type"]
            hidden = fields.get("h_" + name)
            if kind == "checkbox":
                if hidden is not None and hidden not in ("enable", "disable"):
                    raise ValueError("WAC104 checkbox state is unsupported")
                if hidden == "enable" or hidden is None and "checked" in control:
                    fields[name] = control.get("value", "on")
            elif kind == "radio":
                if (
                    hidden == control.get("value")
                    or hidden is None
                    and "checked" in control
                ):
                    fields[name] = control.get("value", "on")
            elif kind == "select":
                options = control["options"]
                value = (
                    hidden
                    if hidden is not None
                    else next(
                        (
                            option.get("value", "")
                            for option in options
                            if "selected" in option
                        ),
                        options[0].get("value", "") if options else "",
                    )
                )
                if not any(option.get("value", "") == value for option in options):
                    raise ValueError("WAC104 select state is unsupported")
                fields[name] = value
        return form["action"], fields
