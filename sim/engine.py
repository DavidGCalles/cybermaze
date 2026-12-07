import logging
import asyncio
import os
import json
from math import ceil

from physics import process_player_movements, process_bullet_movements
from state import WorldState
from network import Network

logger = logging.getLogger(__name__)

# --- Game Logic ---

def find_clear_position(spawn_cell, map_data, players_list, cell_size, radius_pixels, max_search=8):
    rows = len(map_data["map"])
    cols = len(map_data["map"][0]) if rows > 0 else 0

    sc = spawn_cell.get("c", 0)
    sr = spawn_cell.get("r", 0)

    cell_radius = max(1, int(ceil(radius_pixels / float(cell_size))))

    def cell_is_free(c, r):
        if c < 0 or r < 0 or r >= rows or c >= cols:
            return False
        return map_data["map"][r][c] == 0

    def collides_with_players(px, py):
        for p in players_list:
            ox = p.get("x", 0)
            oy = p.get("y", 0)
            dx = ox - px
            dy = oy - py
            if dx * dx + dy * dy < (2 * radius_pixels) ** 2:
                return True
        return False

    # search in expanding square rings around spawn cell
    for d in range(0, max_search + 1):
        for dx in range(-d, d + 1):
            for dy in range(-d, d + 1):
                # only check perimeter of current ring to prefer closer spots
                if abs(dx) != d and abs(dy) != d and d != 0:
                    continue
                c = sc + dx
                r = sr + dy
                # ensure candidate cell and neighbors within cell_radius are free (no walls)
                ok = True
                for nc in range(c - cell_radius, c + cell_radius + 1):
                    for nr in range(r - cell_radius, r + cell_radius + 1):
                        if not cell_is_free(nc, nr):
                            ok = False
                            break
                    if not ok:
                        break
                if not ok:
                    continue

                # convert to pixel center
                px = c * cell_size + cell_size / 2
                py = r * cell_size + cell_size / 2

                if collides_with_players(px, py):
                    continue

                return px, py

    # fallback: spawn center
    return spawn_cell["c"] * cell_size + cell_size / 2, spawn_cell["r"] * cell_size + cell_size / 2


async def async_instantiate_player(network: Network, controller_id: str, state: WorldState, spawn: dict, map_data: dict, cell_size: int):
    player = await network.get_player_by_controller(controller_id)
    if not player:
        logger.warning("Failed to obtain player for controller %s", controller_id)
        return

    pid = f"p_{controller_id}"

    players = state.get_players()
    default_radius = cell_size* 0.35
    px, py = find_clear_position(spawn, map_data, players, cell_size, default_radius)


    stats_data = player.get("stats", {})
    if isinstance(stats_data, str):
        try:
            stats_data = json.loads(stats_data)
        except json.JSONDecodeError:
            stats_data = {}
    
    level = player.get("level", 1)
    base_hp = stats_data.get("base_hp", 100)
    base_energy = stats_data.get("base_energy", 100)
    
    max_hp = base_hp * (level * 0.8)
    max_energy = base_energy * (level * 0.6)

    ent = {
        "id": pid,
        "db_id": player.get("id"),
        "x": px,
        "y": py,
        "angle": 0.0,
        "color": player.get("neon_color", "#ffffff"),
        "hp": max_hp,
        "energy": max_energy,
        "max_hp": max_hp,
        "max_energy": max_energy,
    }

    # Story 002-003: the dummy is a persistent shootable target; it must NOT be
    # removed when a real player joins.
    state.add_player(ent)
    logger.info("Instantiated player %s for controller %s", pid, controller_id)


async def async_execute_trigger_behavior(network: Network, player_entity, rule, state: WorldState):
    """Runs the corresponding logic when a trigger's condition is met."""
    behavior_type = rule.get("behavior_type")
    payload = rule.get("payload", {})
    if not behavior_type:
        return

    logger.info("Executing trigger for %s: %s with %s", player_entity['id'], behavior_type, payload)

    if isinstance(payload, str):
        payload = json.loads(payload)

    if behavior_type == "CHANGE_PHASE":
        target_phase = payload.get("target_phase")
        if target_phase:
            state.set_game_phase(target_phase)

    elif behavior_type == "EQUIP_LOADOUT":
        db_id = player_entity.get("db_id")
        if not db_id:
            return
        
        update_payload = {}
        if "neon_color" in payload:
            new_color = payload.get("neon_color")
            update_payload["neon_color"] = new_color
            player_entity["color"] = new_color
        
        if update_payload:
            await network.update_player(db_id, update_payload)


class Engine:
    def __init__(self, network: Network, state: WorldState, map_data: dict, spawn: dict, cell_size: int, player_speed: float, player_radius: float):
        self.network = network
        self.state = state
        self.map_data = map_data
        self.spawn = spawn
        self.cell_size = cell_size
        self.player_speed = player_speed
        self.player_radius = player_radius
        self.dummy_player_instantiated = False
        self.params = {}
        self.params_task = None


    async def async_instantiate_dummy_player(self):
        pid = "p_x"
        cid = "x"
        
        players = self.state.get_players()
        default_radius = self.cell_size * 0.35
        # Story 002-003: static, brainless dummy at the center of the Hangar
        rows = len(self.map_data["map"])
        cols = len(self.map_data["map"][0]) if rows > 0 else 0
        center_cell = {"c": cols // 2, "r": rows // 2}
        px, py = find_clear_position(center_cell, self.map_data, players, self.cell_size, default_radius)

        ent = {
            "id": pid,
            "db_id": None,
            "is_dummy": True,
            "x": px,
            "y": py,
            "angle": 0.0,
            "color": "#00ffff",
            "hp": 100,
            "energy": 100,
            "max_hp": 100,
            "max_energy": 100,
        }
        self.state.add_player(ent)
        self.state.add_instantiated_player(cid)
        self.dummy_player_instantiated = True
        logger.info("Instantiated dummy player %s at hangar center (%.1f, %.1f)", pid, px, py)

    async def async_fetch_and_apply_params(self):
        """Periodically fetches dynamic parameters from the CRUD backend."""
        while True:
            try:
                params = await self.network.fetch_params()
                if params:
                    self.params = params
                    logger.info("Updated dynamic params: %s", self.params)
            except Exception as e:
                logger.error("Failed to fetch dynamic params: %s", e, exc_info=True)
            await asyncio.sleep(30)

    async def tick(self):
        # world["events"] is a per-tick delta: it is broadcast once at the end
        # of this tick (Engine.run) and cleared here at the start of the next
        # one, so the 60 Hz WS payload cannot grow without bound (cybermaze #5).
        self.state.world["events"] = []

        if not self.dummy_player_instantiated:
            await self.async_instantiate_dummy_player()

        self.state.increment_tick()

        # Handle controller inputs
        for cid, info in list(self.network.controllers.items()):
            evt = info.get("event") if isinstance(info, dict) else info
            if not isinstance(evt, dict):
                continue

            if evt.get("connected") and cid not in self.state.known_controllers:
                self.state.add_known_controller(cid)
                asyncio.create_task(self.network.upsert_controller(evt))

            # Shooting logic (debounce per trigger press)
            axes = evt.get("axes", {})
            rt_axis = axes.get("rt", 0)
            pid = f"p_{cid}"
            
            last_rt_pressed = self.state.get_player_shooting_state(pid).get("last_rt_pressed", False)
            current_rt_pressed = rt_axis > 0.5

            if current_rt_pressed and not last_rt_pressed:
                player = next((p for p in self.state.get_players() if p.get("id") == pid), None)
                if player:
                    energy_cost = self.params.get("entity_ratios", {}).get("BULLET_ENERGY_COST", 20)
                    if player["energy"] >= energy_cost:
                        player["energy"] -= energy_cost
                        bullet_id = f"b_{cid}_{self.state.world['tick']}"
                        new_bullet = {
                            "id": bullet_id,
                            "owner_id": pid,
                            "x": player["x"],
                            "y": player["y"],
                            "angle": player["angle"],
                            "color": player["color"],
                        }
                        self.state.world["entities"]["bullets"].append(new_bullet)
            
            self.state.update_player_shooting_state(pid, "last_rt_pressed", current_rt_pressed)


            buttons = evt.get("buttons", {})
            if buttons.get("start") and cid not in self.state.instantiated_players:
                self.state.add_instantiated_player(cid)
                asyncio.create_task(async_instantiate_player(self.network, cid, self.state, self.spawn, self.map_data, self.cell_size))

        # Physics and movements
        players_list = self.state.get_players()
        deadzone = float(os.getenv("SIM_DEADZONE", "0.1"))
        default_speed = self.cell_size * 0.09
        default_radius = self.cell_size * 0.35
        speed = self.player_speed if self.player_speed is not None else default_speed
        radius_px = self.player_radius if self.player_radius is not None else default_radius

        # Story 002-003: the dummy is static and brainless — no auto-input is
        # synthesized for it anymore; it just stands in the hangar center.

        process_player_movements(self.state.world, self.network.controllers, self.state.instantiated_players,
                                    self.state.grid, speed, radius_px, deadzone)

        # Process bullet movements
        ratios = self.params.get("entity_ratios", {})
        bullet_speed_ratio = ratios.get("BULLET_SPEED", 0.2)
        bullet_radius_ratio = ratios.get("BULLET_RADIUS", 0.1)
        bullet_damage = float(ratios.get("BULLET_DAMAGE", 10.0))
        bullet_speed = self.cell_size * bullet_speed_ratio
        bullet_radius = self.cell_size * bullet_radius_ratio
        process_bullet_movements(self.state.world, self.state.grid, bullet_speed, bullet_radius,
                                 target_radius_px=radius_px, damage=bullet_damage)


        # Process triggers
        trigger_zones = self.map_data.get("triggerZones", [])
        for p in players_list:
            p.pop("active_trigger", None)
            player_in_zone = False
            for zone in trigger_zones:
                rect, rule = zone.get("rect", [0,0,0,0]), zone.get("rule", {})
                player_x, player_y = p["x"], p["y"]
                zone_x, zone_y = rect[0] * self.cell_size, rect[1] * self.cell_size
                zone_w, zone_h = rect[2] * self.cell_size, rect[3] * self.cell_size
                
                closest_x = max(zone_x, min(player_x, zone_x + zone_w))
                closest_y = max(zone_y, min(player_y, zone_y + zone_h))
                distance_x, distance_y = player_x - closest_x, player_y - closest_y

                interaction_radius = radius_px
                mode = rule.get("activation_mode")
                if mode == "BUTTON_EDGE":
                    interaction_radius += 4

                if (distance_x**2 + distance_y**2) < (interaction_radius**2):
                    player_in_zone = True
                    pid = p["id"]
                    if pid not in self.state.player_trigger_states:
                        self.state.player_trigger_states[pid] = {}

                    cid = pid.split('_')[1]
                    buttons = self.network.controllers.get(cid, {}).get("event", {}).get("buttons", {})
                    
                    if rule.get("behavior_type") == "REGEN":
                        # Repair pad (cybermaze #3): continuous regen while the
                        # player stays inside the zone, not a one-shot
                        # BUTTON_EDGE / TIME_HOLD behavior.
                        regen_payload = rule.get("payload", {})
                        if isinstance(regen_payload, str):
                            try:
                                regen_payload = json.loads(regen_payload)
                            except json.JSONDecodeError:
                                regen_payload = {}
                        if not isinstance(regen_payload, dict):
                            regen_payload = {}
                        ratios = self.params.get("entity_ratios", {})
                        energy_per_sec = float(regen_payload.get("energy_per_sec", ratios.get("ENERGY_REGEN_PER_SEC", 10.0)))
                        hp_per_sec = float(regen_payload.get("hp_per_sec", ratios.get("HP_REGEN_PER_SEC", 5.0)))
                        dt = 1.0 / 60.0  # Engine.run ticks at 60 Hz
                        p["energy"] = min(p.get("max_energy", p["energy"]), p["energy"] + energy_per_sec * dt)
                        p["hp"] = min(p.get("max_hp", p["hp"]), p["hp"] + hp_per_sec * dt)
                        p["active_trigger"] = {"type": "regen"}
                    elif mode == "BUTTON_EDGE":
                        p["active_trigger"] = {"type": "button", "label": "SOUTH"}
                        last_south = self.state.get_player_trigger_state(pid).get("last_south_button", False)
                        current_south = buttons.get("south", False)
                        if current_south and not last_south:
                            asyncio.create_task(async_execute_trigger_behavior(self.network, p, rule, self.state))
                        self.state.update_player_trigger_state(pid, "last_south_button", current_south)

                    elif mode == "TIME_HOLD":
                        progress = self.state.get_player_trigger_state(pid).get("progress", 0) + 1
                        self.state.update_player_trigger_state(pid, "progress", progress)
                        threshold = rule.get("activation_threshold", 1)
                        normalized_progress = min(progress / threshold, 1.0)
                        p["active_trigger"] = {"type": "hold", "progress": normalized_progress}
                        if normalized_progress >= 1.0:
                            asyncio.create_task(async_execute_trigger_behavior(self.network, p, rule, self.state))
                            self.state.update_player_trigger_state(pid, "progress", 0)
                    break
            
            if not player_in_zone:
                pid = p.get("id")
                if pid and pid in self.state.player_trigger_states:
                    self.state.remove_player_trigger_state(pid)


    async def run(self):
        self.params_task = asyncio.create_task(self.async_fetch_and_apply_params())
        interval = 1.0 / 60.0  # 60Hz
        try:
            while True:
                await self.tick()
                await self.network.broadcast(self.state.world)
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            return
        finally:
            if self.params_task:
                self.params_task.cancel()
            await self.network.close()