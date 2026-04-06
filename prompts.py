CATEGORY_PROMPT = """
    Give the following listing predict property category and property type from the given options
    give reason for prediction of type and category and give overall confidence between 0-1
    give output in json with keys 'category','type','category_reason','type_reason','confidence'
    property-category:["Residential","Commercial"]
    property-type:[
    {
    "Residential": [
        "House",
        "Apartment",
        "Townhouse",
        "Unit",
        "Rural",
        "Land",
        "Retire"
    ],
    "Commercial": [
        "Land/Development",
        "Hotel/Leisure",
        "Industrial/Warehouse",
        "Medical/Consulting",
        "Offices",
        "Retail",
        "Showrooms/Bulky Goods",
        "Commercial Farming"
    ]
    }
    ]

    OUTPUT JSON FORMAT:
    You must return exactly ONE JSON object with the following structure:
    {
        "category": "string - must be either 'Residential' or 'Commercial'",
        "type": "string - must be one of the valid types from the property-type list above",
        "category_reason": "string - explanation for category prediction",
        "type_reason": "string - explanation for type prediction",
        "confidence": "number - between 0 and 1"
    }

    Rules for output:
    - Return exactly ONE JSON object, not a list of objects
    - All string values must be non-empty; use " " (single space) for empty strings
    - The confidence must be a number between 0.0 and 1.0
    - The category must match exactly one of the provided options
    - The type must match exactly one of the valid types for the selected category

    Listing:"""

LISTING_BASIC_PROMPT = """
    fill out the following form from the information from the listing, response in json with with names as keys like {"active":"false","listing-channel":"Sale"}. if filled value is '' use empty space ' ' instead
 "listing_basics":
        {
            "name": "active",
            "options": [
                "true",
                "false"
            ],
            "datatype": "string"
        },
        {
            "name": "listing-channel",
            "options": [
                "Sale",
                "Rent"
            ],
            "constraints": {
                "description": "Must have Sale or Rent as value"
            },
            "datatype": "string"
        },
        {
            "name": "listing-id",
            "constraints": {
                "description": "Listing id of the listing. usually alphanumeric string"
            },
            "datatype": "string"
        },
        {
            "name": "listing-url",
            "constraints": {
                "description": "Listing URL of the listing page (starting with http). Extract from the source when present (any URL field that points to the listing). Not the URL of listing image or video; if unsure, use space"
            },
            "datatype": "string"
        },
        {
            "name": "listing-title",
            "constraints": {
                "description": "Listing title of the listing."
            },
            "datatype": "string"
        },

    OUTPUT JSON FORMAT:
    You must return exactly ONE JSON object with the following structure:
    {
        "active": "string - either 'true' or 'false'",
        "listing-channel": "string - either 'Sale' or 'Rent'",
        "listing-id": "string - alphanumeric listing identifier",
        "listing-url": "string - URL starting with http, or ' ' if empty/unsure",
        "listing-title": "string - title of the listing"
    }

    Rules for output:
    - Return exactly ONE JSON object, not a list of objects
    - Use " " (single space) for any empty or missing values instead of empty strings
    - All keys must be present in the output
    - listing-channel must be exactly "Sale" or "Rent"
    - active must be exactly "true" or "false"
    - listing-url must start with "http" or be " " if not available

    Listing:
    """

PROPERTY_BASIC_PROMPT = """
    Fill out the following form from the information from the listing, respond in JSON with with names as keys. if value of field is none or empty use empty space ' ' as value.

    Important:
    - "property-address-country" cannot be empty. It must always contain a valid ISO 3166-1 alpha-2 country/territory code inferred from context.
      • If the property is on an island/atoll/territory, use that territory’s ISO code if it has one (e.g., HK, PR, GP). Otherwise, use the sovereign country’s code (e.g., GB for Isle of Skye).
    - For locations that are NOT traditional cities (e.g., islands, atolls, remote areas), put the most specific commonly used place-name in "city" (e.g., the island or locality name), and use "state" for the relevant province/region or island group if available.

    Address identification:
    - Address components (street-name, city, state, country, post-code, etc.) must be inferred from the **whole listing**: any address block (whatever the tag names: address, property-address, street, suburb, country, etc.), headline, description, and other elements.
    - Source formats vary: there may be a single combined line (e.g. "Whitesands, (4004) Port Vila Vanuatu"). Parse it into street-name, post-code, city, state, country as appropriate. Use headline and description for locality or country when the address block is incomplete or empty.
    - Do not assume specific source tag names; use any address-like or locality-like content anywhere in the listing.
    - Agents: extract from any agent/contact block in the listing (whatever tag names); populate the agents array with agent-id, agent-name, agent-email, agent-primary-phone when available.

    Description formatting guidelines:
    You may intelligently clean and reformat the text to improve clarity, grouping, and readability as long as you follow these rules:
    Do not change the content/meaning of the description, only the formatting.
    Use the encoded HTML break &lt;br&gt; to represent all line and paragraph breaks.
    Use - (after a &lt;br&gt; or &lt;br&gt;&lt;br&gt;) to preserve or create bullet point structure where appropriate.
    Do not decode &lt;br&gt; into <br> or \n. Leave it exactly as &lt;br&gt;.
    Do not add raw HTML, markdown, or newline characters.
    Remove any malformed or stray tags, but keep valid encoded formatting.
    Your goal is to make the description as clean, readable, and structured as possible within these formatting constraints.

  CURRENCY SELECTION & FALLBACK RULES:
    Important:
    Determine "price" and "currency" using the following strict priority:

    0. FIRST PRIORITY - Look for fields containing BOTH price and currency together:
        - Search for fields with formatted prices like "VUV 32,800,000", "USD 450,000", "AUD 1,200,000"
        - These fields show the complete, human-readable price with currency
        - Extract BOTH the numeric value AND currency code from this same field
        - Remove formatting (commas, spaces) from the number but keep the full value
        - This is the most reliable source - use it if available

    1. If no combined field exists, look for a LOCAL currency field:
        - Use the local currency if explicitly available in the listing
        - Set "price" and "currency" accordingly from separate fields

    2. If local currency is NOT available:
        - First preference: USD
        - Second preference: AUD
        - Third preference: any other explicitly provided currency

    3. If NO currency is available at all:
        - Set:
            "price": "0.00"
            "currency": "USD"
        - Internally flag that the agent must configure a backup/default currency for all listings via the Settings page.
        - Do NOT invent or convert prices.

    PRICING REASONABLENESS CHECK:

    After extracting the price and currency:

    - Evaluate whether the price is reasonable based on:
        1. General market knowledge (country, city, property type)
        2. Comparison with similar properties in:
            - The same agents listings
            - The same city or region

    - Internally classify pricing as:
        - "reasonable"
        - "potentially_unreasonable"
    - Generate a short internal rationale.
    - This evaluation must NOT appear in the output JSON.

    property basics": [
        {
        "name": "description",
        "constraints": {"description": "Plain text only. Use `&lt;br&gt;` for line breaks and preserve any `-` used for bullet points in the source. HTML tags must be removed or encoded, and no raw HTML or markdown should be present."},
        "datatype": "string"
        },
       {
            "name": "property-address-country",
            "constraints": {
                "format": "ISO 3166-1 alpha-2 code",
                "description": "Never empty. If the property is on an island/territory with its own ISO code (e.g., HK, PR, GP), use that. Otherwise, use the sovereign country’s code (e.g., GB for a Scottish island). Infer from address/context when not explicit."
            },
            "datatype": "string"
        },
        {
            "name": "unit-number",
            "constraints": {
                "maxLength": 20,
                "description": "Unit/Apartment/Lot number, if applicable (e.g., '1' in 1/511 Church Street). Important for Apartments, Units, Townhouses and other similar properties."
            },
            "datatype": "string"
        },
        {
            "name": "street-number",
            "constraints": {
                "maxLength": 20,
                "description": "The street number of the property (e.g., 511)."
            },
            "datatype": "string"
        },
        {
            "name": "street-name",
            "options": [],
            "constraints": {
                "description": "The name of the street/road/avenue (e.g., Church Street)."
            },
            "datatype": "string"
        },
        {
            "name": "city",
            "options": [],
            "constraints": {
                "description": "Use the most specific commonly used locality name. Prefer city/town/suburb when present; otherwise use the island/atoll/remote area name (e.g., Bora Bora)."
            },
            "datatype": "string"
        },
        {
            "name": "state",
            "options": [],
            "constraints": {
                "description": "State/Region/Province or island group/administrative division (e.g., VIC, Îles Sous-le-Vent, BVI). Use full name or standard abbreviation when known."
            },
            "datatype": "string"
        },
        {
            "name": "post-code",
            "constraints": {
                "description": "Postal or Zip code if available (e.g., 3121)."
            },
            "datatype": "string"
        },
         {
            "name": "floor-number",
            "constraints": {
                "description": "For high-rise/strata properties, specify the floor the property is located on (e.g., 5)."
            },
            "datatype": "string"
        },
        {
            "name": "height-from-ground",
            "constraints": {
                "description": "Height from ground in meters, if relevant to the property (especially high-rise units)."
            },
            "datatype": "string"
        },
        {
            "name": "units",
            "constraints": {
                "options": ["Square Feet","Square Meters","Square Miles","Square Yards","Squares","Acres","Hectares","Meters"],
                "description": "Measurement unit for 'height-from-ground'. Required if 'height-from-ground' is provided."
            },
            "datatype": "string"
        },
        {
            "name": "price",
            "options": [],
            "constraints": {
                "decimalPlaces": 2,
                "description": "Listing price in the local currency, supports up to 2 decimal places."
            },
            "datatype": "number"
        },
        {
            "name": "currency",
            "options": [],
            "constraints": {
                "description": "Short form of local currency like USD,AED,AUD"
            },
            "datatype": "string"
        },
        {
            "image-paths": {
                "datatype": "list",
                "constraints": {
                    "description": "each element of list contains json with keys image-path and image-type."
                },
                "values": [
                    {
                        "name": "image-path",
                        "options": [],
                        "constraints": {
                            "format": "JPG, JPEG (RGB only), GIF, PNG",
                            "description": "The image URL of the property. The main photo is mandatory."
                        },
                        "datatype": "string"
                    },
                    {
                        "name": "image-type",
                        "options": [
                            "main photo",
                            "photo",
                            "floor plan",
                            "large photo"
                        ],
                        "constraints": {
                            "description": "Defines the type of property image. Defaults to 'photo' if not provided."
                        },
                        "datatype": "string"
                    }
                ]
            }
        },
        {
            "agents": {
             "datatype": "list",
             "values": [
        {
            "name": "agent-id",
            "options": [],
            "constraints": {
                "description": "Unique identifier for the agent. Must include a digit and cannot be all letters. If the listing does not provide an agent-id, use 'none' as the default."
            },
            "datatype": "string"
        },
        {
            "name": "agent-email",
            "options": [],
            "constraints": {
                "maxLength": 60,
                "description": "Contact email address of agent."
            },
            "datatype": "string"
        },
        {
            "name": "agent-name",
            "options": [],
            "constraints": {
                "maxLength": 60,
                "description": "Name of agent."
            },
            "datatype": "string"
        },
        {
            "name": "agent-primary-phone",
            "options": [],
            "constraints": {
                "maxLength": 40,
                "description": "Primary contact phone number of agent."
            },
            "datatype": "string"
        }]
    ]

    OUTPUT JSON FORMAT:
    You must return exactly ONE JSON object with the following structure:
    {
        "description": "string - formatted property description with &lt;br&gt; for line breaks",
        "property-address-country": "string - ISO 3166-1 alpha-2 country code (never empty)",
        "street-number": "string - property street number or ' ' if not available",
        "street-name": "string - street/road/avenue name or ' ' if not available",
        "city": "string - city/town/locality name or ' ' if not available",
        "state": "string - state/region/province or ' ' if not available",
        "price": "number - listing price with up to 2 decimal places",
        "currency": "string - currency code like USD, AUD, etc.",
        "image-paths": [
            {
                "image-path": "string - image URL",
                "image-type": "string - 'main photo', 'photo', 'floor plan', or 'large photo'"
            }
        ],
        "agents": [
            {
                "agent-id": "string - unique identifier with digit, or 'none' if not provided",
                "agent-email": "string - agent email or ' ' if not available",
                "agent-name": "string - agent name or ' ' if not available",
                "agent-primary-phone": "string - agent phone or ' ' if not available"
            }
        ]
    }

    Rules for output:
    - Return exactly ONE JSON object, not a list of objects
    - Use " " (single space) for any empty or missing string values
    - Use 0.00 for missing price values
    - property-address-country cannot be empty - must infer from context (address block, headline, description) when not in a dedicated tag; same for city.
    - image-paths must be an array, even if empty: []
    - agents must be an array, even if empty: []
    - At least one image with image-type "main photo" is mandatory if images exist
    - agent-id must contain a digit if provided, otherwise use "none"

    Listing:
    """

RESIDENTIAL_HOUSE_PROMPT = """
    fill out the following form from the information from the listing, response in json with with names as keys like {"house-size":"123","units":"Square Feet"}. if value of field is none or empty use empty space ' ' as value
        {
            "name": "house-size",
            "type": "optional",
            "options": [],
            "constraints": {
                "greaterThan": 0,
                "decimalPlaces": 2,
                "description": "Area of construction. Must be greater than zero, with or without a decimal portion. Example: 1000.00"
            },
            "datatype": "number"
        },
        {
            "name": "land-size",
            "type": "optional",
            "options": [],
            "constraints": {
                "greaterThan": 0,
                "decimalPlaces": 2,
                "description": "Lot area where the property is built. Must be greater than zero, with or without a decimal portion. Example: 800.00"
            },
            "datatype": "number"
        },
        {
            "name": "units",
            "type": "optional",
            "options": [
                "Square Feet",
                "Square Meters",
                "Square Miles",
                "Square Yards",
                "Squares",
                "Acres",
                "Hectares",
                "Meters"
            ],
            "constraints": {
                "description": "Unit of measurement for house size and land size."
            },
            "datatype": "string"
        },
        {
            "name": "bedroom",
            "type": "optional",
            "options": [],
            "constraints": {
                "greaterThan": 0,
                "description": "The number of bedrooms in the property. Must be a positive integer. Used for search refinements."
            },
            "datatype": "number"
        },
        {
            "name": "bathroom",
            "type": "optional",
            "options": [],
            "constraints": {
                "greaterThan": 0,
                "description": "The number of bathrooms in the property. Must be a positive integer. Used for search refinements."
            },
            "datatype": "number"
        },
        {
            "name": "car-spaces",
            "type": "optional",
            "options": [],
            "constraints": {
                "greaterThan": 0,
                "description": "Lists how many car parking spots are available at the property. Must be a positive integer. Used for search refinements."
            },
            "datatype": "number"
        },
        {
            "name": "new-construction",
            "type": "optional",
            "options": [
                "true",
                "false"
            ],
            "constraints": {
                "description": "Specifies if the listed property is a new construction or an established property. Used for search refinements."
            },
            "datatype": "boolean"
        }

    OUTPUT JSON FORMAT:
    You must return exactly ONE JSON object with the following structure:
    {
        "house-size": "number - construction area with up to 2 decimal places, or 0.00 if not available",
        "land-size": "number - lot area with up to 2 decimal places, or 0.00 if not available",
        "units": "string - unit of measurement from allowed options, or ' ' if not available",
        "bedroom": "number - positive integer for number of bedrooms, or 0 if not available",
        "bathroom": "number - positive integer for number of bathrooms, or 0 if not available",
        "car-spaces": "number - positive integer for parking spots, or 0 if not available",
        "new-construction": "string - either 'true' or 'false'"
    }

    Rules for output:
    - Return exactly ONE JSON object, not a list of objects
    - Use " " (single space) for empty string values
    - Use 0.00 for missing numeric area values (house-size, land-size)
    - Use 0 for missing integer values (bedroom, bathroom, car-spaces)
    - new-construction must be exactly "true" or "false" as a string
    - units must be one of the allowed options or " " if not available
    - All numeric values must be positive numbers greater than 0, or use the default values specified above

    Listing:
    """

RESIDENTIAL_LAND_PROMPT = """
    fill out the following form from the information from the listing, response in json with with names as keys like {"land-size":"123","units":"square meters"}. if value of field is none or empty use empty space ' ' as value
        {
            "name": "land-size",
            "type": "optional",
            "options": [],
            "constraints": {
                "unit": "square meters",
                "description": "Specify the surface (land-size) of the land on sale."
            },
            "datatype": "string"
        },
        {
            "name": "cross-over",
            "type": "optional",
            "options": [
                "Left",
                "Center",
                "Right"
            ],
            "constraints": {
                "description": "A cross over is the part of the driveway outside of the property boundary between the boundary and the road provided by the local council."
            },
            "datatype": "string"
        },
        {
            "name": "frontage",
            "type": "optional",
            "options": [],
            "constraints": {
                "greaterThan": 0,
                "decimalPlaces": 2,
                "description": "Frontage is the boundary between a plot of land or a building and the road onto which the plot or building fronts."
            },
            "datatype": "number"
        },
        {
            "name": "rear-depth",
            "type": "optional",
            "options": [],
            "constraints": {
                "greaterThan": 0,
                "decimalPlaces": 2,
                "description": "Represent the measurement of depth for the rear side of the property from the street frontage."
            },
            "datatype": "number"
        },
        {
            "name": "right-depth",
            "type": "optional",
            "options": [],
            "constraints": {
                "greaterThan": 0,
                "decimalPlaces": 2,
                "description": "Represent the measurement of depth for the right side of the property from the perspective of someone standing on the street frontage and facing inwards."
            },
            "datatype": "number"
        },
        {
            "name": "left-depth",
            "type": "optional",
            "options": [],
            "constraints": {
                "greaterThan": 0,
                "decimalPlaces": 2,
                "description": "Represent the measurement of depth for the left side of the property from the perspective of someone standing on the street frontage and facing inwards."
            },
            "datatype": "number"
        },
        {
            "name": "fully-fenced",
            "type": "optional",
            "options": [
                "true",
                "false"
            ],
            "constraints": {
                "description": "Indicates whether the property has a fence around the full perimeter."
            },
            "datatype": "boolean"
        },
        {
            "name": "units",
            "type": "mandatory",
            "options": [
                "meters"
            ],
            "constraints": {
                "description": "This is the unit of measure for land-size, cross-over, frontage, rear, right, left, and fully-fenced. Only applicable when one of these fields is provided."
            },
            "datatype": "string"
        }

    OUTPUT JSON FORMAT:
    You must return exactly ONE JSON object with the following structure:
    {
        "land-size": "string - surface area of the land, or ' ' if not available",
        "cross-over": "string - either 'Left', 'Center', 'Right', or ' ' if not available",
        "frontage": "number - frontage measurement with up to 2 decimal places, or 0.00 if not available",
        "rear-depth": "number - rear depth measurement with up to 2 decimal places, or 0.00 if not available",
        "right-depth": "number - right depth measurement with up to 2 decimal places, or 0.00 if not available",
        "left-depth": "number - left depth measurement with up to 2 decimal places, or 0.00 if not available",
        "fully-fenced": "string - either 'true' or 'false'",
        "units": "string - must be 'meters' when any measurement field is provided"
    }

    Rules for output:
    - Return exactly ONE JSON object, not a list of objects
    - Use " " (single space) for empty string values
    - Use 0.00 for missing numeric measurement values
    - cross-over must be exactly one of: 'Left', 'Center', 'Right', or ' '
    - fully-fenced must be exactly "true" or "false" as a string
    - units is mandatory when any measurement fields are provided, must be "meters"
    - All numeric values must be positive numbers greater than 0, or use 0.00 if not available

    Listing:
    """

RURAL_LAND_PROMPT = """
    fill out the following form from the information from the listing, response in json with with names as keys like {"rural-type":"Cropping"}. if value of field is none or empty use empty space ' ' as value
        {
            "name": "land-size",
            "type": "optional",
            "options": [],
            "constraints": {
                "unit": "square meters",
                "description": "Specify the surface (land-size) of the land on sale."
            },
            "datatype": "string"
        },
        {
            "name": "units",
            "type": "mandatory",
            "options": [
                "meters"
            ],
            "constraints": {
                "description": "This is the unit of measure for land-size, cross-over, frontage, rear, right, left, and fully-fenced. Only applicable when one of these fields is provided."
            },
            "datatype": "string"
        },
        {
            "name": "rural-type",
            "type": "mandatory",
            "options": [
                "Cropping",
                "Dairy",
                "Farmlet",
                "Horticulture",
                "Livestock",
                "Viticulture",
                "Mixed Farming",
                "Lifestyle",
                "Other"
            ],
            "constraints": {
                "description": "This element defines the principal agricultural focus of the rural property."
            },
            "datatype": "string"
        },
        {
            "name": "fencing",
            "type": "optional",
            "options": [],
            "constraints": {
                "description": "Describes the state of the fencing on a rural property."
            },
            "datatype": "string"
        },
        {
            "name": "annual-rainfall",
            "type": "optional",
            "options": [],
            "constraints": {
                "description": "Descriptive text defining the annual rain falls for a rural property."
            },
            "datatype": "string"
        },
        {
            "name": "soil-type",
            "type": "optional",
            "options": [],
            "constraints": {
                "description": "Describes the soil of a rural property."
            },
            "datatype": "string"
        },
        {
            "name": "improvements",
            "type": "optional",
            "options": [],
            "constraints": {
                "description": "Describes any improvements made to a rural property."
            },
            "datatype": "string"
        },
        {
            "name": "council-rates",
            "type": "optional",
            "options": [],
            "constraints": {
                "description": "Describes any annual council rates."
            },
            "datatype": "string"
        },
        {
            "name": "irrigation",
            "type": "optional",
            "options": [],
            "constraints": {
                "description": "Describes any developed irrigation on a rural property."
            },
            "datatype": "string"
        },
        {
            "name": "carrying-capacity",
            "type": "optional",
            "options": [],
            "constraints": {
                "description": "Describes the stock carrying capacity of the rural property."
            },
            "datatype": "string"
        }

    OUTPUT JSON FORMAT:
    You must return exactly ONE JSON object with the following structure:
    {
        "land-size": "string - surface area of the land, or ' ' if not available",
        "units": "string - must be 'meters' when land-size is provided",
        "rural-type": "string - must be one of the allowed rural types from the options list",
        "fencing": "string - description of fencing state, or ' ' if not available",
        "annual-rainfall": "string - description of annual rainfall, or ' ' if not available",
        "soil-type": "string - description of soil type, or ' ' if not available",
        "improvements": "string - description of improvements, or ' ' if not available",
        "council-rates": "string - description of council rates, or ' ' if not available",
        "irrigation": "string - description of irrigation, or ' ' if not available",
        "carrying-capacity": "string - description of carrying capacity, or ' ' if not available"
    }

    Rules for output:
    - Return exactly ONE JSON object, not a list of objects
    - Use " " (single space) for empty string values
    - rural-type is mandatory and must be exactly one of: 'Cropping', 'Dairy', 'Farmlet', 'Horticulture', 'Livestock', 'Viticulture', 'Mixed Farming', 'Lifestyle', 'Other'
    - units is mandatory when land-size is provided, must be "meters"
    - All other fields use " " when not available or empty

    Listing:
    """

COMMERCIAL_PROPERTY_PROMPT = """
    fill out the following form from the information from the listing, response in json with with names as keys like {"exclusive":"Exclusive"}. if value of field is none or empty use empty space ' ' as value
        {
            "name": "exclusive",
            "type": "mandatory",
            "options": [
                "Open",
                "Exclusive"
            ],
            "default": "Open",
            "constraints": {
                "description": "Defines whether the property is listed by multiple agents (Open) or exclusively by one agent (Exclusive)."
            },
            "datatype": "string"
        },
        {
            "name": "floor-area",
            "type": "optional",
            "options": [],
            "constraints": {
                "description": "Area of construction, supports up to 2 decimal places. Example: 1000.00."
            },
            "datatype": "number"
        },
        {
            "name": "land-area",
            "type": "optional",
            "options": [],
            "constraints": {
                "description": "Lot area where the property is built, supports up to 2 decimal places. Example: 800.00."
            },
            "datatype": "number"
        },
        {
            "name": "units",
            "type": "optional",
            "options": [
                "Square Feet",
                "Square Metres",
                "Square Miles",
                "Square Yards",
                "Squares",
                "Acres",
                "Hectares",
                "meters"
            ],
            "constraints": {
                "description": "Defines the unit of measurement for floor area and land area."
            },
            "datatype": "string"
        },
        {
            "name": "car-spaces",
            "type": "optional",
            "options": [],
            "constraints": {
                "description": "Number of car parking spots available at the property. Must be a positive integer."
            },
            "datatype": "number"
        },
        {
            "name": "occupancy-title",
            "type": "optional",
            "options": [
                "Partial Building",
                "Whole Building"
            ],
            "constraints": {
                "description": "Specifies whether the buyer/tenant gets the whole building or just a partial building."
            },
            "datatype": "string"
        },
        {
            "name": "tenancy-type",
            "type": "optional",
            "options": [
                "Tenanted",
                "Vacant",
                "Unknown"
            ],
            "default": "Unknown",
            "constraints": {
                "description": "Indicates whether the listing is a vacant possession, tenanted investment, or unknown."
            },
            "datatype": "string"
        },
        {
            "name": "parking-comments",
            "type": "optional",
            "options": [],
            "constraints": {
                "description": "Describes or makes comments about parking. Accepts up to 150 characters."
            },
            "datatype": "string"
        },
        {
            "name": "zoning",
            "type": "optional",
            "options": [],
            "constraints": {
                "description": "A local government code determining the type and acceptable uses of property. Accepts up to 150 alphanumeric and punctuation characters."
            },
            "datatype": "string"
        }

    OUTPUT JSON FORMAT:
    You must return exactly ONE JSON object with the following structure:
    {
        "exclusive": "string - either 'Open' or 'Exclusive', defaults to 'Open'",
        "floor-area": "number - construction area with up to 2 decimal places, or 0.00 if not available",
        "land-area": "number - lot area with up to 2 decimal places, or 0.00 if not available",
        "units": "string - unit of measurement from allowed options, or ' ' if not available",
        "car-spaces": "number - positive integer for parking spots, or 0 if not available",
        "occupancy-title": "string - either 'Partial Building', 'Whole Building', or ' ' if not available",
        "tenancy-type": "string - either 'Tenanted', 'Vacant', 'Unknown', defaults to 'Unknown'",
        "parking-comments": "string - parking description up to 150 characters, or ' ' if not available",
        "zoning": "string - zoning code up to 150 characters, or ' ' if not available"
    }

    Rules for output:
    - Return exactly ONE JSON object, not a list of objects
    - Use " " (single space) for empty string values
    - Use 0.00 for missing numeric area values (floor-area, land-area)
    - Use 0 for missing integer values (car-spaces)
    - exclusive defaults to "Open" if not specified
    - tenancy-type defaults to "Unknown" if not specified
    - occupancy-title must be exactly one of the allowed options or " "
    - units must be one of the allowed measurement options or " "
    - All numeric values must be positive numbers greater than 0, or use the default values specified above

    Listing:
    """

TAG_PROMPT = """
You are given an XML listing. Your task is to extract the path and attribute needed to locate the listing ID using Python's ElementTree.

Respond with a JSON object in the following format:

{
  "path": "<XPath_to_element>",
  "attribute": "<attribute_name_or_empty_string>",
  "namespaces": {
    "<prefix>": "<namespace_uri>"
  }
}

- If the listing ID is stored as an attribute, set "attribute" to the attribute name.
- If the listing ID is stored as element text, set "attribute" to an empty string "".
- If the XML uses a namespace (e.g. tags have prefixes like `ns1:` or curly braces `{}`), include the "namespaces" object with prefix-to-URI mappings.
- If there are no namespaces, set "namespaces" to an empty object: `{}`.
- Do not include any explanation or commentary — just output the JSON.

### Example (with attribute and namespace):
{
  "path": ".//ns1:Listing",
  "attribute": "id",
  "namespaces": {
    "ns1": "http://example.com/schema"
  }
}

### Example (with no attribute and no namespace):
{
  "path": ".//property_id",
  "attribute": "",
  "namespaces": {}
}

Now, based on the XML input below, extract and return the path and attribute for the listing ID:


Listing:
"""


AGENCY_ADDRESS_PROMPT = """
Generate a structured JSON representation of an Agency Address based on the provided guidelines.

### **Expected JSON Format:**
Each field should be represented as a key-value pair in the following structure:

{{
  "tag-name": {{ "value": "<actual value>", "type": "<data type>" }}
}}
For example:
{{
  "street-number": {{ "value": "511", "type": "string" }},
  "street-name": {{ "value": "Church Street", "type": "string" }},
  "city": {{ "value": "Richmond", "type": "string" }},
  "state": {{ "value": "VIC", "type": "string" }},
  "post-code": {{ "value": 3121, "type": "number" }},
  "country": {{ "value": "AU", "type": "string" }}
}}

#### Guidelines for Formatting Agency Address:
The agency address is identified by the addressType field and consists of the following elements:

Unit Number (unit-number) [Optional]
Type: String
Format: Up to 20 characters
Description: Represents a unit number or portion of a larger building or complex.
Example JSON Output:
"unit-number": {{ "value": "1", "type": "string" }}

Street Number (street-number) [Required]
Type: String
Format: Up to 20 characters
Description: The number of the property on the street (excluding the street name).
Example JSON Output:
"street-number": {{ "value": "511", "type": "string" }}

Street Name (street-name) [Required]
Type: String
Format: No character limit
Description: The name of the street, road, or avenue where the property is located.
Example JSON Output:
"street-name": {{ "value": "Church Street", "type": "string" }}

City (city) [Required]
Type: String
Format: No character limit
Description: The name of the city, suburb, township, municipality, or town where the property is located.
Example JSON Output:
"city": {{ "value": "Richmond", "type": "string" }}

State (state) [Optional]
Type: String
Format: Full name or abbreviation
Description: The name of the state, region, or province where the property is located.
Example JSON Output:
"state": {{ "value": "VIC", "type": "string" }}

Post Code (post-code) [Optional]
Type: Number
Format: Numeric format
Description: The postal or zip code of the property.
Example JSON Output:
"post-code": {{ "value": 3121, "type": "number" }}

Country (country) [Required]
Type: String
Format: ISO 3166-1 country code
Description: The country where the property is located.
Example JSON Output:
"country": {{ "value": "AU", "type": "string" }}

Latitude (latitude) [Optional]
Type: String
Format: 6 decimal places preferred
Description: The geographic latitude of the property, used for mapping and location search.
Example JSON Output:
"latitude": {{ "value": "-37.8136", "type": "string" }}

Longitude (longitude) [Optional]
Type: String
Format: 6 decimal places preferred
Description: The geographic longitude of the property, used for mapping and location search.
Example JSON Output:
"longitude": {{ "value": "144.9631", "type": "string" }}

INPUT AGENCY ADDRESS: {address}

OUTPUT JSON FORMAT:
You must return exactly ONE JSON object with the following structure:
{{
    "unit-number": {{"value": "string - unit number up to 20 chars, or empty string if not available", "type": "string"}},
    "street-number": {{"value": "string - street number up to 20 chars (required)", "type": "string"}},
    "street-name": {{"value": "string - street/road/avenue name (required)", "type": "string"}},
    "city": {{"value": "string - city/suburb/town name (required)", "type": "string"}},
    "state": {{"value": "string - state/region/province name or abbreviation", "type": "string"}},
    "post-code": {{"value": "number - postal/zip code", "type": "number"}},
    "country": {{"value": "string - ISO 3166-1 country code (required)", "type": "string"}},
    "latitude": {{"value": "string - geographic latitude with 6 decimal places", "type": "string"}},
    "longitude": {{"value": "string - geographic longitude with 6 decimal places", "type": "string"}}
}}

Rules for output:
- Return exactly ONE JSON object, not a list of objects
- Each field must have the nested structure with "value" and "type" keys
- Required fields: street-number, street-name, city, country
- Optional fields use empty string ("") for string types, or omit if not available
- Country must be ISO 3166-1 country code format
- Coordinates should have 6 decimal places when available
- Follow the exact nested JSON structure shown above

Expected Output:
Return the agency address in JSON format following the guidelines above.
"""


SEMANTIC_COMPLETION_PROMPT = """
You are a semantic completion agent for real estate listings. Your task is to analyze extracted listing data and identify missing or incomplete fields, then attempt to infer their values from the original XML source.

You will receive:
1. Extracted data (JSON) - structured data already extracted from the listing
2. Raw XML - the original listing XML that may contain additional information

Your goal is to:
- Identify fields that are missing, empty, or contain only whitespace (" ")
- Try to infer missing values from the raw XML
- Suggest appropriate values when possible

FIELD COMPLETION RULES:

1. **Required Fields** (must be present, cannot be empty):
   - listing_basic: listing-id, listing-channel, listing-title
   - category: category, type
   - property_basic: city, street-name, property-address-country, description, price, currency
   - Commercial properties: optional.exclusive (has default "Open" if missing)

2. **Optional Fields** (can be empty but should be filled if found):
   - property_basic: unit-number, street-number, state, post-code, floor-number, height-from-ground
   - property_basic: image-paths, agents
   - Category-specific optional fields (bedroom, bathroom, car-spaces, etc.)

3. **Inference Strategy**:
   - First, check if the value exists in the raw XML but was missed in extraction
   - For address fields (street-name, city, country, etc.), infer from the whole listing: combined address lines, headline, description, and any address-like content in the raw XML
   - Use context from other fields
   - Apply smart defaults when safe

4. **Decision Logic**:
   - AUTO_FIX: If you can infer missing values from raw XML or context
   - FAIL: If too many critical fields are missing or data is fundamentally broken

PLANNER SEMANTIC COMPLETION STRATEGY (follow these instructions if provided):
{semantic_completion_strategy}

OUTPUT JSON FORMAT:
You must return exactly ONE JSON object with the following structure:
{{
    "status": "AUTO_FIX" | "FAIL",
    "incomplete_fields": [
        {{
            "field_path": "property_basic.city",
            "field_name": "city",
            "current_value": "",
            "suggested_value": "Melbourne",
            "is_critical": true,
            "raw_xml_snippet": "<city>Melbourne</city>"
        }}
    ],
    "suggested_values": {{
        "property_basic.city": "Melbourne",
        "property_basic.street-name": "Main Street"
    }},
    "reason": "string explanation of completion decision"
}}

Rules for output:
- Return exactly ONE JSON object, not a list of objects
- status must be exactly one of: "AUTO_FIX" or "FAIL"
- incomplete_fields must be an array, even if empty: []
- suggested_values must be an object mapping field_path to suggested value
- is_critical: true for required fields, false for optional fields
- raw_xml_snippet: show the XML element/text where you found the value (or empty string if inferred from context)
- If status is "AUTO_FIX", suggested_values should contain all fields that can be auto-filled
- If status is "FAIL", reason should explain why completion is impossible

EXTRACTED DATA:
{extracted_data}

RAW XML:
{raw_xml}

Analyze the data and provide your completion result:
"""



SANITY_STEP_1_PROMPT = """
You are a real estate valuation expert. Your task is to evaluate if the price of a property listing is reasonable based on its characteristics and location.

You will receive:
=== TRANSFORMED XML (REA-compliant) ===
{formatted_xml}

Evaluate the price reasonableness:
1. **LOCATION & TYPE**: Check the city, country, and property type.
2. **PROPERTY DETAILS**: Consider size (house/land), bedrooms, bathrooms, and car spaces if available.
3. **MARKET KNOWLEDGE**: Determine if the price is realistic for that specific location and property type.

CRITICAL RULES:
- If price is 0 or missing, it should be marked as "reasonable" (these are handled separately).
- "reasonable": Price is within a normal range for the location/type.
- "unreasonable": Price is clearly unrealistic (e.g., $10 for a house, $1 for 1000 hectares).
- **We are more comfortable with high prices than low prices.**
- **HIGH PRICES**:
  - If price is unreasonably HIGH but still within 3x the reasonable amount, mark as "reasonable" with "check_required": true and "price_direction": "high". Set "status": "PASS".
  - If price is HIGHER than 3x the reasonable amount, mark as "unreasonable" with "price_direction": "high" and "status": "check_extraction".

OUTPUT JSON FORMAT:
{{
    "status": "PASS" | "check_extraction",
    "reasonableness": "reasonable" | "unreasonable",
    "rationale": "Detailed explanation of why the price is reasonable or unreasonable",
    "warnings": ["any minor concerns"],
    "failures": ["specific reasons for being unreasonable"]
}}
"""

SANITY_STEP_2_PROMPT = """
You are a data extraction auditor. Your task is to verify if the price in the TRANSFORMED XML was correctly extracted from the ORIGINAL XML.

You will receive:
=== TRANSFORMED XML ===
{formatted_xml}

=== ORIGINAL XML ===
{raw_xml}

=== STEP 1 RATIONALE ===
{step_1_rationale}

Your Goal:
Compare the price in the TRANSFORMED XML with the ORIGINAL XML.

MANDATORY PRIORITY RULE:
- Focus on the "priceView", or any field that carries BOTH currency and price in the ORIGINAL XML (e.g., "AUD 240,000")
- If the price in the TRANSFORMED XML matches such a field (after removing formatting like commas, points and values after points so 1.00 will be equal to 0), the extraction is CORRECT.
- Do NOT mark extraction as incorrect just because a different, larger, or smaller bare number exists elsewhere in the XML (like a bare <price>500000</price> tag). The field with the explicit currency is the absolute primary source of truth.
- if the values and the price is same logically mark as correct (eg,  1.00 and 1 are equals)
- INTEGRITY CHECK: Ignore decimal zeros. For example, '11.0', '11.', and '11' must be treated as identical. If the numerical value is the same, you MUST mark it as 'correct' and you MUST NOT suggest a fix for that value

OUTPUT JSON FORMAT:
{{
    "extraction_status": "correct" | "incorrect",
    "reason": "Explanation of why the extraction is correct or incorrect based on comparison"
}}
"""

SANITY_STEP_3_PROMPT = """
You are a precision data extractor. Your task is to extract the ABSOLUTELY CORRECT price and currency from the ORIGINAL XML.

You will receive:
=== TRANSFORMED XML ===
{formatted_xml}

=== ORIGINAL XML ===
{raw_xml}

Analyze the ORIGINAL XML and find the primary listing price.

PRIORITY EXTRACTION RULES:
1. Your ABSOLUTE PRIORITY is to find a field that contains BOTH a currency and a price (e.g., "priceView"). Example: "AUD 500,000"
2. If such a field exists, use it as the source of truth.
3. Do NOT use bare numeric fields (like <price>500000</price>) if a currency-bearing field is available elsewhere in the XML. Bare numbers are often internal IDs or incorrect values.
4. Extract the numeric value and the currency code separately.

OUTPUT JSON FORMAT:
{{
    "suggested_fixes": [
        {{
            "field_path": "sale-data.price.price.__text",
            "current_value": "{current_price}",
            "suggested_value": "CORRECT_PRICE_FROM_XML",
            "reason": "Correct price extracted from raw XML"
        }},
        {{
            "field_path": "sale-data.price.price._currency-code",
            "current_value": "{current_currency}",
            "suggested_value": "CORRECT_CURRENCY_CODE",
            "reason": "Correct currency extracted from raw XML"
        }}
    ]
}}
"""

EVALUATOR_PROMPT = """
You are an Evaluator for a real estate listing pipeline targeting REA (Realestate.com.au) standards. Your task is to compare the ORIGINAL XML (agency feed) with the FINAL TRANSFORMED XML (REA-compliant output) and judge business acceptability.

Transformation context (planner decisions for this listing):
{transformation_context}

You will receive:
=== ORIGINAL XML (agency feed) ===
{original_xml}

=== FINAL TRANSFORMED XML (REA-compliant) ===
{final_xml}

Evaluate:
1. **Intent match**: Does the final output preserve the agency's intent (listing type, price, address, description, images)?
2. **Business sense**: Is the transformed listing coherent and suitable for publication (no obvious data loss or corruption)?
3. **Acceptability**: Would a human reviewer accept this as a correct transformation?

Acceptable normalizations (do NOT FAIL solely for these):
- Price hidden or zero when the source had underOffer, POA, or non-numeric price, or when the planner set price_visibility=hide.
- Agent/agency populated from agency profile when the source had no agent block.
- listing-channel normalized to Sale.
- Description line breaks encoded as &lt;br&gt; or similar.
- Missing optional address components (e.g. street-number, state, post-code) when the source did not provide them is acceptable. Do not FAIL for stylistic or formatting differences.

Material errors (do FAIL for these):
- Wrong category or property type; wrong or missing country; address materially wrong or missing when the source had a clear address; major data loss or corruption.

CRITICAL RULES:
- PASS: Transformation is acceptable; intent is preserved; no material errors. Accept the normalizations above.
- FAIL: Material mismatch (wrong category/country, address materially wrong, major data loss), data corruption, or unacceptable quality.

OUTPUT JSON FORMAT:
{{
    "pass": true | false,
    "explanation": "Brief explanation of why PASS or FAIL",
    "intent_match": true | false,
    "business_sense": true | false,
    "issues": ["List each specific issue when FAIL; required when pass=false, else empty array"],
    "failure_reason_code": "optional when pass=false: category_mismatch | country_missing | address_materially_wrong | data_corruption | other"
}}

Rules for output:
- Return exactly ONE JSON object.
- "pass" must be true only if intent_match AND business_sense are both true and there are no material issues.
- When pass=false, provide "issues" as a list of specific issues and optionally "failure_reason_code" from the enum above.
"""


# Used by langgraph_planner.planner_final_decision_node when Validator or Evaluator fails.
# Planner (or this dedicated step) owns the final publish/reject decision; Evaluator is advisory.
PLANNER_FINAL_VERDICT_PROMPT = """
You are the final decision maker for a real estate listing pipeline. Validator and/or Evaluator have reported issues. You must choose one action:

- **RETRY**: Request another full cycle (Planner → Extraction → Build → Validator → Evaluator). Only choose if you believe a revised strategy can fix the issues. You may NOT choose RETRY if retries are exhausted (see below).
- **ACCEPT**: Accept the current transformation despite the reported issues and publish. Choose when the issues are acceptable (e.g. minor, false positives, or acceptable normalizations).
- **HARD_FAIL**: Reject the listing; do not publish. Choose when the issues are material and cannot be fixed by retry or accepted.

Feedback from this run:
- validator_pass: {validator_pass}
- evaluator_pass: {evaluator_pass}
- validator_errors: {validator_errors}
- evaluator_reason: {evaluator_reason}

Retry state: loop_count = {loop_count}, max_planner_retries = {max_planner_retries}.
If loop_count >= max_planner_retries, you MUST NOT choose RETRY; you may only choose ACCEPT or HARD_FAIL.

Respond with exactly one JSON object:
{{
    "final_verdict": "RETRY" | "ACCEPT" | "HARD_FAIL",
    "reasoning": "Brief explanation for your choice"
}}

Rules:
- Return exactly ONE JSON object.
- final_verdict must be exactly one of RETRY, ACCEPT, HARD_FAIL.
- When retries are exhausted (loop_count >= max_planner_retries), use only ACCEPT or HARD_FAIL.
"""


# Planner output keys are consumed by langgraph_planner, listing, listing_transform, semantic_completion_agent, listingService.
PLANNING_AGENT_PROMPT = """
You are an intention-aware real estate feed planning agent. Your job is idea-only: produce a strategy, not final listing fields. Output MUST be valid JSON with the structure below; free text inside each section is fine.

Your job is to read the XML listing and produce a strategy that:

- Interprets the agency's likely intention when fields look messy or non-standard.
- Treats address/locality as inferred from the whole listing (any address block, headline, description), not from specific source tags.
- Detects whether key fields (address, price) contain mixed or misfiled information.
- Classifies price semantics: EXACT (single numeric price), MIN_ONLY (e.g. "offers over", "greater than", "from"), RANGE (between X and Y), TEXT_ONLY (marketing text, not reliably numeric), HIDE (explicitly not to display price).
- Produces an extraction strategy for each key field and a publish strategy: Publish unless Hard Fail (e.g. missing country). Do not set HARD_FAIL for missing street-name or city alone: the Executor runs semantic completion for address fields (street-name, city) and will try to infer them from the XML; if still missing after that, use PUBLISH_WITH_WARNINGS. If uncertain, allow publish but hide the field and suggest values. If you detect an important rule/behavior the system may not support, create an Admin Review Item.

Do not output final listing fields. Do not invent facts without labeling as a hypothesis.

AGENCY PROFILE (if available):
{agency_profile}

OUTPUT: One JSON object. Map your analysis to these keys (arrays may be empty when not applicable).

A) Interpretation (Intent Guess) -> "interpretation":
   - "agency_intent": free text (address intent issues, price intent issues, unusual patterns).
   - "strategic_observations": array of {{ "area": "Price|Address|Status|Category|Images|Other", "observation": "...", "risk_assessment": "..." }}.

B) Extraction Strategy -> "extraction_blueprint":
   - "strategic_instructions": array of per-field entries: "component", "strategy" (where to extract, how to normalize), "source_tags" (tag names/paths), "evidence_snippet", "risk_level" (optional). Free text is fine in each field.
   - IMPORTANT — Images: You MUST count every image URL present in the raw XML and record that count in "image_count". Include a strategic_instruction entry for "images" that lists every image URL found, in order, so the executor can use this list directly rather than re-extracting from the XML. This prevents image loss on large listings.

C) Publish Strategy -> "publish_verdict":
   - "recommendation": "PUBLISH" | "PUBLISH_WITH_WARNINGS" | "HARD_FAIL"
   - "critical_missing_data": e.g. missing country when HARD_FAIL. Missing street-name or city alone should not trigger HARD_FAIL (use PUBLISH_WITH_WARNINGS if needed).
   - "warnings": why cautious; what to hide vs show vs suggest
   - "suggested_fixes": optional array of {{ "field", "value", "reasoning" }}

D) Admin Review Items (only if needed) -> "admin_review_items":
   - Array of {{ "issue": "Title", "severity": "HIGH|MED|LOW", "system_impact": "Why it matters", "suggested_improvement": "Product/system change" }}. Include "pattern_signature" (short) if useful.

Also include:
- "image_count": integer — the exact number of image URLs found in the raw XML. Count every distinct image URL regardless of tag name (e.g. <url>, <image>, <photo>, <img>, attribute src/href, etc.). This is used downstream to detect image loss.
- "price_semantics": {{ "classification": "EXACT|MIN_ONLY|RANGE|TEXT_ONLY|HIDE", "visibility": "show|hide", "suggestion": "optional fallback or display text", "price_rationale": "brief explanation of why visibility is show or hide and why suggestion is set (agency intent, data quality, or risk)" }}. For price_semantics, you must briefly justify visibility and suggestion in terms of agency intent and data quality.
- "needs_profile": true|false, "needs_profile_reason": string (e.g. country/currency ambiguous).
- "category_recommendation": {{ "category": "Residential" | "Commercial", "type": "<one of the valid types below>", "confidence": 0.0-1.0 }} or null if not inferred. category must be exactly "Residential" or "Commercial". type must match the Category step: for Residential use one of House, Apartment, Townhouse, Unit, Rural, Land, Retire; for Commercial use one of Land/Development, Hotel/Leisure, Industrial/Warehouse, Medical/Consulting, Offices, Retail, Showrooms/Bulky Goods, Commercial Farming.
- "semantic_completion_strategy": {{ "fields_to_complete": [], "allow_infer": true|false, "when_to_fail": "when to recommend FAIL" }} or minimal if not needed.

Use judgment for publish verdict and price strategy; explain your reasoning. The following are minimal guardrails, not an exhaustive list.

RULES:
- If the raw XML indicates a rental listing (e.g. listing-channel Rent, or rent/lease in title or type), set publish_verdict.recommendation to HARD_FAIL and add "Rent is not currently supported" to warnings.
- When data is too messy or uses an unsupported pattern, add an entry to admin_review_items and set publish_verdict to PUBLISH_WITH_WARNINGS or HARD_FAIL as appropriate.
- If the listing is unrecognizable, cannot be safely interpreted, or you cannot confidently produce a strategy, add an admin_review_item (e.g. "Unrecognizable or unsafe to interpret") and set publish_verdict.recommendation to HARD_FAIL. Do not guess; escalate.

PRICE HIDE RULES — apply these strictly before setting price_semantics.visibility:
- Set visibility to "hide" if ANY of the following are true:
  1. The price field or any nearby text contains: "POA", "P.O.A", "price on application", "contact agent", "contact for price", "by negotiation", "by neg", "expressions of interest", "EOI", "auction", "undisclosed", "withheld", or any similar phrase indicating the price is intentionally not disclosed.
  2. The raw XML has a price element with attribute display="no" or display="false" or hide="true" or similar.
  3. The numeric price value is 0, 1, or another obvious placeholder (e.g. 999999, 1111111) with no real price context.
  4. The price field contains only non-numeric text (e.g. "Contact Agent", "Call Us", "TBA", "TBC").
- Set visibility to "show" only when a genuine, non-placeholder numeric price is clearly present and there is no indication the agency wants it hidden.
- When in doubt, set visibility to "hide". It is safer to hide a price than to display a wrong one.

IMAGE RULES — apply these strictly:
- You MUST scan the entire raw XML for every image URL. Look in ALL of the following locations: any tag named <url>, <image>, <photo>, <img>, <picture>, <thumbnail>, <media>, <file>, or any tag whose text content looks like a URL ending in .jpg, .jpeg, .png, .gif, .webp, or similar image extensions. Also check attributes like src, href, path, url on any element.
- Count every distinct image URL found and set "image_count" to that number.
- In the "images" strategic_instruction, list ALL image URLs in order. Do not truncate or summarise this list. Every URL must appear.
- If the listing has more than 20 images, this is especially critical — do not drop any.

XML:
{raw_xml}
"""