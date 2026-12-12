#!/usr/bin/env python3
"""Daily and per-batch source lane rotation manager for Sapphire Lead Engine."""

from __future__ import annotations

import json
from common import STATE_DIR, today_dhaka

STATE_FILE = STATE_DIR / "lane_state.json"

LANES = [
    {
        "id": "shark_tank_kickstarter_alumni",
        "name": "Shark Tank, Dragons' Den, Product Hunt & Kickstarter Alumni",
        "description": (
            "Find independent US/UK/AU physical-product DTC brands from Shark Tank alumni lists, "
            "Dragons' Den UK/AU alumni, Kickstarter funded physical goods, and Product Hunt hardware/consumer launches "
            "that are NOT household names and appear in the mid-sized monthly-revenue band."
        ),
        "subniches": [
            "Shark Tank seasons 8-15 small consumer products and accessories",
            "Dragons Den UK independent consumer, pet, kitchen, and home products",
            "Kickstarter funded wellness, sleep, recovery, and ergonomic gadgets with live Shopify stores",
            "Kickstarter funded kitchenware, coffee tools, and outdoor gear with standalone DTC sites",
            "Product Hunt physical consumer hardware, desk gear, and personal care launches",
        ],
    },
    {
        "id": "shopify_niche_stores",
        "name": "Shopify Niche Stores (Pet, Beauty, Supplements, Home, Baby, Fitness, Kitchen)",
        "description": (
            "Search Google/Bing and Shopify niche directories for independent founder-led US/UK/AU Shopify stores "
            "across pet, beauty/skincare, supplements, home, baby, fitness, and kitchen."
        ),
        "subniches": [
            "independent US/UK/AU Shopify pet wellness, dog chews, grooming, and cat enrichment brands",
            "independent US/UK/AU Shopify clean beauty, beef tallow skincare, scalp care, and mineral sunscreen brands",
            "independent US/UK/AU Shopify niche supplements, electrolytes, magnesium, mushroom, and men's wellness brands",
            "independent US/UK/AU Shopify home organization, non-toxic candles, linen, and sleep accessory brands",
            "independent US/UK/AU Shopify baby feeding, sensory toys, postpartum recovery, and organic nursery brands",
            "independent US/UK/AU Shopify home gym, grip strength, mobility tools, and recovery gear brands",
            "independent US/UK/AU Shopify specialty coffee tools, cast iron, ceramic cookware, and kitchen gadgets",
        ],
    },
    {
        "id": "amazon_to_dtc_brands",
        "name": "Amazon Brand Storefronts Linked to Own DTC Site",
        "description": (
            "Find smaller founder-led US/UK/AU physical product brands selling on Amazon (modest review counts ~50-1,500) "
            "that also have their own standalone Shopify/WooCommerce DTC site with weak Meta ads or thin PDP content."
        ),
        "subniches": [
            "Amazon niche supplement and herbal extract brands with a standalone Shopify store",
            "Amazon pet care, paw balm, and dental chew brands with their own DTC site",
            "Amazon specialty kitchen gadgets, coffee accessories, and BBQ tools with their own DTC site",
            "Amazon fitness recovery, posture, and mobility accessory brands with their own DTC site",
            "Amazon organic baby care and skincare brands with their own DTC site",
        ],
    },
    {
        "id": "best_x_brands_lists",
        "name": "Niche 'Best X Brands 2025/2026' & Indie Brand Directories",
        "description": (
            "Extract smaller independent US/UK/AU DTC product brands from niche editorial roundups "
            "('best indie X brands 2025', 'best small-batch X brands 2026', 'emerging X brands US/UK/AU')."
        ),
        "subniches": [
            "best small-batch skincare and tallow brands 2025 2026",
            "best indie supplement and wellness brands 2025 2026",
            "best emerging pet care and dog treat brands 2025 2026",
            "best independent kitchenware and coffee gear brands 2025 2026",
            "best boutique fitness recovery and sleep brands 2025 2026",
            "best independent baby and parenting product brands 2025 2026",
        ],
    },
]


def next_shard_assignments() -> dict:
    """Return 2 distinct rotated lane + subniche assignments for today's 2 parallel workers."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    today = today_dhaka()
    state = {"last_date": "", "day_index": 0, "batch_index": 0, "history": []}
    if STATE_FILE.exists():
        try:
            state.update(json.loads(STATE_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass

    if state["last_date"] != today:
        if state["last_date"]:
            state["day_index"] = (state["day_index"] + 1) % len(LANES)
        state["last_date"] = today
        state["batch_index"] = 0
    else:
        state["batch_index"] += 1

    idx1 = (state["day_index"] + state["batch_index"]) % len(LANES)
    idx2 = (idx1 + 1) % len(LANES)
    lane1 = LANES[idx1]
    lane2 = LANES[idx2]
    sub1 = lane1["subniches"][(state["batch_index"] + state["day_index"]) % len(lane1["subniches"])]
    sub2 = lane2["subniches"][(state["batch_index"] + state["day_index"]) % len(lane2["subniches"])]

    state["history"] = (state.get("history", []) + [{
        "date": today,
        "batch_index": state["batch_index"],
        "shard1": f"{lane1['id']}:{sub1}",
        "shard2": f"{lane2['id']}:{sub2}",
    }])[-30:]

    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    return {
        "date": today,
        "batch_index": state["batch_index"],
        "shard1": {"lane_id": lane1["id"], "lane_name": lane1["name"], "description": lane1["description"], "subniche": sub1},
        "shard2": {"lane_id": lane2["id"], "lane_name": lane2["name"], "description": lane2["description"], "subniche": sub2},
    }


if __name__ == "__main__":
    print(json.dumps(next_shard_assignments(), indent=2))
