"""Owner forms for the supported, declarative family definition."""
import re

from django import forms

from . import families


class FamilyForm(forms.Form):
    label = forms.CharField(label="Family name", max_length=40, help_text="One product, for example Ball valve.")
    version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    description = forms.CharField(label="Customer description", max_length=120,
                                  help_text="{label} is the family name. Add details by their name in braces, for example {label} {Bore} mm.")
    # Session 31 (D-196): which customer-visible details appear in the customer description. Only fields already set as
    # customer-visible are offered; this never changes a field's visibility.
    description_fields = forms.MultipleChoiceField(
        label="Customer-visible details in the description", required=False, widget=forms.CheckboxSelectMultiple,
        help_text="Tick the details that tell your products apart for a customer. Unticking removes it from the "
                  "description; ticking adds it at the end. Only customer-visible details are listed.")
    description_shown = forms.CharField(required=False, widget=forms.HiddenInput)
    comparisons = forms.CharField(label="Sizes that must be larger than another", required=False, max_length=250,
                                  widget=forms.Textarea(attrs={"rows": 2}),
                                  help_text="Optional, one per line, for example Outside diameter > Bore.")
    key = forms.RegexField(r"^[a-z][a-z0-9_]{1,11}$", label="Internal name", max_length=12, required=False,
                           help_text="Made from the family name when left empty. It can't be changed later.")

    def clean(self):
        data = super().clean()
        if not data.get("key") and data.get("label") and "key" not in self.errors:
            data["key"] = _name(data["label"], 12)
        return data

    @staticmethod
    def rules(text, keys):
        """"Outside diameter > Bore" (names or internal names) as stored rules."""
        rules = []
        for line in text.splitlines():
            if not line.strip():
                continue
            larger, sign, smaller = (part.strip() for part in line.partition(">"))
            if not sign or _key_of(larger, keys) is None or _key_of(smaller, keys) is None:
                raise forms.ValidationError(f"“{line.strip()}”: write the name of one detail, >, and the name of another.")
            rules.append({"type": "greater_than", "field": _key_of(larger, keys), "than": _key_of(smaller, keys)})
        return rules

    @staticmethod
    def template(text, keys):
        """{Bore} in the customer description becomes the stored {bore_mm}."""
        return re.sub(r"\{([^{}]+)\}", lambda m: "{" + ("label" if m[1].strip().lower() == "label" else _key_of(m[1], keys) or m[1]) + "}", text)

    def offer_description_fields(self, spec):
        """The current definition's customer-visible details, ticked when the description already uses them."""
        public = [(f["key"], f["label"]) for f in spec.get("fields", []) if f.get("access") == "public"]
        self.fields["description_fields"].choices = public
        used = [k for k, _l in public if "{" + k + "}" in spec.get("description", "")]
        self.initial.setdefault("description_fields", used)
        self.initial.setdefault("description_shown", ",".join(used))
        return public

    @staticmethod
    def apply_description_fields(template, ticked, shown, public):
        """Add newly ticked details at the end and remove unticked ones; the owner's other wording is kept."""
        before = {k for k in shown.split(",") if k}
        for key in [k for k, _l in public if k in before and k not in ticked]:
            template = re.sub(r"\s*\{" + re.escape(key) + r"\}", "", template)
        for key in [k for k, _l in public if k in ticked and k not in before]:
            if "{" + key + "}" not in template:
                template = template.rstrip() + " {" + key + "}"
        return template.strip()

    @staticmethod
    def initial_for(spec):
        return {"key": spec.get("key", ""), "label": spec.get("label", ""), "version": spec.get("version", 0),
                "description": _in_words(spec.get("description", "{label}"), spec),
                "comparisons": "\n".join(f"{_words_of(r['field'], spec)} > {_words_of(r['than'], spec)}" for r in spec.get("rules", []))}


def _name(label, limit, unit=""):
    """A stable internal name from a label: "Outside diameter (mm)" in millimetres -> outside_diameter_mm."""
    base = re.sub(r"[^a-z0-9]+", "_", re.sub(r"\(.*?\)", "", label.lower())).strip("_").lstrip("0123456789_") or "detail"
    tail = "_mm" if unit == "mm" and not base.endswith("_mm") else ""
    base = base[:limit - len(tail)].rstrip("_") + tail
    return base if len(base) > 1 else base + "_1"


def _key_of(said, keys):
    """The internal name of a detail the owner wrote by its label or its internal name; None when there is none."""
    fold = lambda text: re.sub(r"\s*\(.*?\)", "", str(text)).strip().lower()
    return next((k for k, label in keys.items() if fold(said) in (k, fold(label))), None)


def _words_of(key, spec):
    """The label of a stored detail without its unit, when no other detail shares it; otherwise the stored name."""
    plain = lambda f: re.sub(r"\s*\(.*?\)", "", f["label"])
    labels = [plain(f) for f in spec.get("fields", [])]
    label = next((plain(f) for f in spec.get("fields", []) if f["key"] == key), key)
    return label if labels.count(label) == 1 else key


def _in_words(template, spec):
    return re.sub(r"\{([a-z0-9_]+)\}", lambda m: m[0] if m[1] == "label" else "{" + _words_of(m[1], spec) + "}", template)


def _list(value):
    return list(dict.fromkeys(part.strip() for part in value.split(",") if part.strip()))


KINDS = {"text": "Text", "decimal": "Measurement or number", "integer": "Whole number", "choice": "Choose from a list"}


class FamilyFieldForm(forms.Form):
    label = forms.CharField(label="Name", max_length=60)
    kind = forms.ChoiceField(label="Kind of value", choices=[(kind, KINDS.get(kind, kind.capitalize())) for kind in families.TYPES])
    unit = forms.ChoiceField(label="Unit", required=False,
                             choices=[("", "None"), ("mm", "Millimetres (measurements only)")])
    access = forms.ChoiceField(label="Who may see it", choices=[("restricted", "Only people allowed to see restricted information"),
                               ("internal", "Our staff"), ("public", "Staff and customers")], initial="restricted")
    choices = forms.CharField(label="List of values, separated by commas", max_length=600, required=False)
    synonyms = forms.CharField(label="Other words people use for it, separated by commas", max_length=248, required=False)
    required = forms.BooleanField(label="Required for approval", required=False)
    reuse = forms.BooleanField(label="Copy it from an approved product", required=False)
    depends_on = forms.CharField(label="Depends on (names of other details, separated by commas)", max_length=120, required=False,
                                 help_text="It is not copied when one of these changes, "
                                           "for example an outside diameter that depends on the bore.")
    key = forms.RegexField(r"^[a-z][a-z0-9_]{1,23}$", label="Internal name", max_length=24, required=False,
                           help_text="Made from the name when left empty.")

    def clean(self):
        data = super().clean()
        if not data.get("key") and data.get("label") and "key" not in self.errors:
            data["key"] = _name(data["label"], 24, data.get("unit", ""))
        return data

    def definition(self, keys):
        data = self.cleaned_data
        return {"key": data["key"], "label": data["label"], "type": data["kind"], "unit": data["unit"],
                "access": data["access"], "required": data["required"], "reuse": data["reuse"],
                "choices": _list(data["choices"]), "synonyms": _list(data["synonyms"]),
                **({"depends_on": [_key_of(d, keys) or d for d in _list(data["depends_on"])]} if data.get("depends_on", "").strip() else {})}

    @staticmethod
    def initial_for(spec, family=None):
        return {"key": spec["key"], "label": spec["label"], "kind": spec["type"], "access": spec["access"],
                "unit": families.field_unit(spec), "required": spec["required"],
                "reuse": spec.get("reuse", spec["access"] == "public" and spec["type"] != "text"),
                "choices": ", ".join(spec.get("choices", [])), "synonyms": ", ".join(spec.get("synonyms", [])),
                "depends_on": ", ".join(_words_of(k, family or {}) for k in spec.get("depends_on", []))}


FamilyFields = forms.formset_factory(FamilyFieldForm, extra=0, min_num=1, max_num=11,
                                     validate_min=True, validate_max=True, absolute_max=11, can_delete=True)
