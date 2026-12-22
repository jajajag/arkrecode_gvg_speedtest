import asyncio
import re

import numpy as np

# An action gauge of >100 means the character is the first to act.
def compute_speed(
        allies: list[tuple[str, float, float, float]],
        enemies: list[tuple[str, float, float]],
        N_sample: int = int(1e6)):
    '''
    allies: list of tuples (name, start_gauge, end_gauge, speed)
    enemy: tuple (name, start_gauge, end_gauge)
    '''
    ally_start_gauge, ally_end_gauge = [], []
    enemy_start_gauge, enemy_end_gauge = [], []

    for i in range(len(allies)):
        # Ranges of allies' action gauges
        ally_start_gauge_lower = max(allies[i][1] - 0.5, 0)
        ally_start_gauge_upper = min(allies[i][1] + 0.5, 5)
        ally_end_gauge_lower = min(allies[i][2] - 0.5, 100)
        ally_end_gauge_upper = min(allies[i][2] + 0.5, 100)
        # Sample allies' action gauges
        ally_start_gauge.append(np.random.uniform(
            ally_start_gauge_lower, ally_start_gauge_upper, N_sample))
        ally_end_gauge.append(np.random.uniform(
            ally_end_gauge_lower, ally_end_gauge_upper, N_sample))

    for i in range(len(enemies)):
        # Ranges of enemies' action gauges
        enemy_start_gauge_lower = max(enemies[i][1] - 0.5, 0)
        enemy_start_gauge_upper = min(enemies[i][1] + 0.5, 5)
        enemy_end_gauge_lower = min(enemies[i][2] - 0.5, 100)
        enemy_end_gauge_upper = min(enemies[i][2] + 0.5, 100)
        # Sample enemies' action gauges
        enemy_start_gauge.append(np.random.uniform(
            enemy_start_gauge_lower, enemy_start_gauge_upper, N_sample))
        enemy_end_gauge.append(np.random.uniform(
            enemy_end_gauge_lower, enemy_end_gauge_upper, N_sample))

    enemy_info = []
    for i in range(len(enemies)):
        # Initialize enemy's speed bounds
        enemy_min_speed, enemy_max_speed = 0, float('inf')
        enemy_speed_cat = []

        for j in range(len(allies)):
            # Compute enemy's speed using Monte Carlo
            enemy_speed = (enemy_end_gauge[i] - enemy_start_gauge[i]) \
                    / (ally_end_gauge[j] - ally_start_gauge[j]) * allies[j][3]
            enemy_min_speed = max(enemy_min_speed, np.min(enemy_speed))
            enemy_max_speed = min(enemy_max_speed, np.max(enemy_speed))
            enemy_speed_cat.append(enemy_speed)

        # Filter out impossible speeds
        enemy_speed_cat = np.concatenate(enemy_speed_cat)
        enemy_speed_cat = enemy_speed_cat[np.where(
            (enemy_speed_cat <= enemy_max_speed) \
            & (enemy_speed_cat >= enemy_min_speed))]

        # Compute mean and median speeds
        mean = np.mean(enemy_speed_cat)
        med = np.median(enemy_speed_cat)
        # Most likely integer speed (mode of rounded samples)
        spd_int = np.rint(enemy_speed_cat).astype(np.int64)
        if spd_int.size == 0:
            # If the initial action gauge is fake, spd_int will be empty
            mode_int = np.nan
        else:
            lo = spd_int.min()
            mode_int = (np.bincount(spd_int - lo).argmax() + lo)
        # Compute ally's minimum speed to act before this enemy
        ally_min_speed = enemy_max_speed / 0.95
        
        enemy_info.append((enemies[i], enemy_min_speed, enemy_max_speed,
                           mean, med, mode_int, ally_min_speed))

    return enemy_info

async def compute_speed_async(*args, **kwargs):
    return await asyncio.to_thread(compute_speed, *args, **kwargs)

# Calculate the probability that chara_1 acts before chara_2
def overtake_prob(v1, v2):
    # Compute the ratio of speeds
    r = v2 / v1

    # 4 possible outcomes (close-form solution dereived by ChatGPT):
    if r <= 19/20:
        return 1.0
    if r >= 20/19:
        return 0.0
    if r <= 1.0:
        p = -200 * r + 381 - 361 / (2 * r)
    else:
        p = 361 / 2 * r - 380 + 200 / r

    return p


def _is_int(token: str) -> bool:
    return re.fullmatch(r"[+-]?\d+", token) is not None


def _mark_first_actor(allies, enemies):
    # Promote a lone 100 end gauge to 101 to mark the first actor.
    end_gauge = [x[2] for x in allies + enemies]
    if not any(v > 100 for v in end_gauge) and end_gauge.count(100) == 1:
        for lst in (allies, enemies):
            for idx, item in enumerate(lst):
                if item[2] == 100:
                    lst[idx] = item[:2] + (101,) + item[3:]


def parse_speed_input(text: str):
    tokens = text.strip().split()
    allies, enemies, character = [], [], []
    pos = 0
    for token in tokens:
        # Character name or action gauges.
        if pos < 3:
            if pos == 0:
                character.append(token)
            else:
                character.append(int(token))
            pos += 1
        else:
            # Speed value marks an ally.
            if token.isdigit():
                character.append(int(token))
                allies.append(tuple(character))
                character = []
                pos = 0
            # Otherwise start the next character; previous one is an enemy.
            else:
                enemies.append(tuple(character))
                character = [token]
                pos = 1
    # Flush the trailing character as an enemy.
    if character:
        enemies.append(tuple(character))
    _mark_first_actor(allies, enemies)
    return allies, enemies


def parse_summary_input(text: str):
    tokens = text.strip().split()
    title = tokens[0]
    allies, enemies = [], []
    i = 1
    while i < len(tokens):
        # Match (name, start_gauge, end_gauge).
        if i + 2 >= len(tokens) or _is_int(tokens[i]) or (not _is_int(tokens[i + 1])) or (not _is_int(tokens[i + 2])):
            i += 1
            continue
        name = tokens[i]
        g1 = int(tokens[i + 1])
        g2 = int(tokens[i + 2])
        i += 3
        # Ally: (name, g1, g2, speed).
        if i < len(tokens) and _is_int(tokens[i]):
            allies.append((name, g1, g2, int(tokens[i])))
            i += 1
            continue
        # Enemy: (name, g1, g2, note).
        note = ""
        if i < len(tokens) and not _is_int(tokens[i]):
            if not (i + 2 < len(tokens) and _is_int(tokens[i + 1]) and _is_int(tokens[i + 2])):
                note = tokens[i]
                i += 1
        enemies.append((name, g1, g2, note))
    _mark_first_actor(allies, enemies)
    return title, allies, enemies
