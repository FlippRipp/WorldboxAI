from wbworldgen.worldgen.base import Step, register


@register
class SocietyFactionsStep(Step):
    id = "society_factions"
    label = "Groups & Communities"
    description = ("Define the people: the organizations, communities, circles and powers "
                   "of this world, and the places they hold.")
    after = "natural_landmarks"
    produces = ("factions",)
    guidance = (
        "Set region to the name of one of the areas the Notable Features step "
        "authored (copy it EXACTLY) where the group is based, so its places "
        "land in the right part of the map. Since this step runs after Notable "
        "Features, you may anchor any group's settlements or significant_landmarks "
        "to an existing landmark OR to the group's primary settlement using "
        "optional 'part_of' and 'relation' ('inside', 'adjacent', 'near', "
        "'separate') fields on objects (e.g. "
        '{"name": "School Gym", "part_of": "Seika High School", "relation": "adjacent"}), '
        "or list bare place names. Any unanchored entry in significant_landmarks "
        "is automatically kept beside the group's first settlement."
    )
    schema = {
        "factions": {"type": "list", "label": "Groups", "rerollable": True, "item_schema": {
            "scope": {
                "type": "string",
                "label": "Map Scope",
                "description": "Which map this group calls home: empty for the main world map, or a parallel map's name from hierarchy_design.",
            },
            "region": {
                "type": "string",
                "label": "Region",
                "description": "Name of one of the Notable Features areas where this group is based; empty if none fits.",
            },
            "name": {"type": "string", "label": "Group Name"},
            "type": {"type": "string", "label": "Group Type"},
            "description": {"type": "text", "label": "Description"},
            "settlements": {"type": "list", "label": "Settlements", "item_type": "string", "description": "Distinct named places this group holds or frequents — either strings or {\"name\", \"part_of\", \"relation\"}."},
            "significant_landmarks": {"type": "list", "label": "Significant Landmarks", "item_type": "string", "description": "Places tied to this group — strings (kept beside the group's first settlement) or {\"name\", \"part_of\", \"relation\": \"adjacent|inside|near|separate\"}."},
            "part_of": {"type": "string", "label": "Part Of", "description": "Optional parent place name this group operates out of.", "conditional": True},
            "relation": {"type": "select", "label": "Relation", "options": ["adjacent", "near", "inside", "separate"], "description": "With part_of: how the group's places attach to the parent.", "conditional": True},
        }},
    }
