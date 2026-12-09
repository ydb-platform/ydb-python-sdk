{% for section in sections.values() -%}
{% for entries in section.values() -%}
{% for text in entries if text -%}
* {{ text }}
{% endfor -%}
{% endfor -%}
{% endfor -%}
{{ "\n" -}}
