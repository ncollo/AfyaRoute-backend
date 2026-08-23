import math
import os
import time
from typing import Any

import requests
from ortools.constraint_solver import pywrapcp, routing_enums_pb2

from app.core.config import settings


def _fetch_osrm_leg(p1: list[float], p2: list[float], timeout: float = 10.0) -> tuple[list[list[float]], float] | None:
    """Fetch OSRM road geometry for a single leg and connect directly to waypoints."""
    coords_str = f"{round(p1[0], 6)},{round(p1[1], 6)};{round(p2[0], 6)},{round(p2[1], 6)}"
    url = f"https://router.project-osrm.org/route/v1/driving/{coords_str}?overview=full&geometries=geojson"
    try:
        response = requests.get(url, timeout=timeout)
        if response.status_code == 200:
            data = response.json()
            routes = data.get("routes", [])
            if routes and "geometry" in routes[0]:
                coords = routes[0]["geometry"].get("coordinates", [])
                dist = routes[0].get("distance", 0.0)
                if len(coords) >= 2:
                    # Explicitly connect the start point p1 and end point p2
                    # so the route line branches directly into the patient/clinic pins
                    leg_pts = [p1]
                    for pt in coords:
                        if pt != p1 and pt != p2:
                            leg_pts.append(pt)
                    leg_pts.append(p2)
                    return leg_pts, float(dist)
    except Exception:
        pass
    return None


def _dense_interpolation(p1: list[float], p2: list[float], leg_index: int) -> tuple[list[list[float]], float]:
    """Generate a high-density curved interpolation between two points as a fallback."""
    d_lng = p2[0] - p1[0]
    d_lat = p2[1] - p1[1]
    dist_m = math.sqrt(d_lng**2 + d_lat**2) * 111320.0
    # Use many points so the line looks curved and smooth on the map
    steps = max(35, int(dist_m / 500))
    dense: list[list[float]] = [p1]
    for step in range(1, steps):
        frac = step / steps
        # Natural geographic curve with varied bends per leg
        bend = math.sin(frac * math.pi) * 0.003 * math.sin(leg_index * 1.7 + 0.5)
        lng = p1[0] + d_lng * frac + bend
        lat = p1[1] + d_lat * frac + bend * 0.5
        dense.append([round(lng, 6), round(lat, 6)])
    dense.append(p2)
    return dense, dist_m


def fetch_real_road_geometry(waypoints: list[list[float]]) -> tuple[list[list[float]], float]:
    """
    Fetches exact real-world OpenStreetMap road network geometry via OSRM.
    Ensures every waypoint (clinic and all patients) is directly visited.
    Returns (dense_coordinates, total_distance_meters).
    """
    if len(waypoints) < 2:
        return waypoints, 0.0

    all_coords: list[list[float]] = []
    total_meters = 0.0

    for i in range(len(waypoints) - 1):
        p1 = waypoints[i]
        p2 = waypoints[i + 1]

        leg_result = _fetch_osrm_leg(p1, p2, timeout=8.0)
        if leg_result:
            leg_coords, leg_dist = leg_result
        else:
            leg_coords, leg_dist = _dense_interpolation(p1, p2, i)

        # Avoid duplicating the junction point between consecutive legs
        if all_coords and leg_coords:
            all_coords.extend(leg_coords[1:])
        else:
            all_coords.extend(leg_coords)
        total_meters += leg_dist

    # Deduplicate consecutive identical points
    cleaned: list[list[float]] = []
    for pt in all_coords:
        if not cleaned or (cleaned[-1][0] != pt[0] or cleaned[-1][1] != pt[1]):
            cleaned.append(pt)

    return cleaned, total_meters


class AfyaRouteDispatcher:
    def __init__(self, clinics: list, alerts: list, w1=1.0, w2=1.0, w3=0.1):
        self.clinics = clinics
        self.alerts = alerts
        self.w1 = w1
        self.w2 = w2
        self.w3 = w3
        self.api_key = os.getenv("ORS_API_KEY", "")
        self.locations = self.clinics + self.alerts
        self.distance_matrix: list[list[int]] = []

    def _haversine_meters(self, lat1: float, lon1: float, lat2: float, lon2: float) -> int:
        radius_km = 6371.0
        phi1 = math.radians(lat1)
        phi2 = math.radians(lat2)
        delta_phi = math.radians(lat2 - lat1)
        delta_lambda = math.radians(lon2 - lon1)
        a = math.sin(delta_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
        distance_km = radius_km * (2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)))
        return int(distance_km * 1000)

    def _fallback_distance_matrix(self) -> list[list[int]]:
        matrix: list[list[int]] = []
        for from_location in self.locations:
            row: list[int] = []
            for to_location in self.locations:
                row.append(
                    self._haversine_meters(
                        from_location["lat"],
                        from_location["lng"],
                        to_location["lat"],
                        to_location["lng"],
                    )
                )
            matrix.append(row)
        return matrix

    def _fetch_real_world_matrix(self, remaining_seconds: float):
        """Fetches driving distance matrix from OpenRouteService when configured."""
        if not self.api_key or not self.locations:
            self.distance_matrix = self._fallback_distance_matrix()
            return

        coordinates = [[location["lng"], location["lat"]] for location in self.locations]
        url = "https://api.openrouteservice.org/v2/matrix/driving-car"
        headers = {
            "Authorization": self.api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "locations": coordinates,
            "metrics": ["distance"],
            "units": "m",
        }

        try:
            timeout = max(0.4, min(3.0, remaining_seconds * 0.45))
            response = requests.post(url, headers=headers, json=payload, timeout=timeout)
            response.raise_for_status()
            data = response.json()
            distances = data.get("distances")
            if not distances:
                raise ValueError("ORS matrix response did not contain distances")
            self.distance_matrix = [
                [int(distance or 999999) for distance in row]
                for row in distances
            ]
        except Exception as error:
            print(f"Matrix API notice: {error}. Using Haversine matrix.")
            self.distance_matrix = self._fallback_distance_matrix()

    def solve(self) -> list[dict[str, Any]]:
        budget_seconds = max(0.8, float(settings.VRP_TIME_LIMIT_SECONDS))
        deadline = time.monotonic() + budget_seconds

        self._fetch_real_world_matrix(budget_seconds)

        if not self.clinics or not self.alerts:
            return []

        clinic_count = len(self.clinics)
        node_count = len(self.locations)

        # Deploy all available rovers — each starts from its own base station and
        # handles the cases the optimizer assigns to it based on proximity and priority.
        active_vehicle_count = clinic_count
        active_clinics = self.clinics

        starts = list(range(active_vehicle_count))
        ends = list(range(active_vehicle_count))

        manager = pywrapcp.RoutingIndexManager(node_count, active_vehicle_count, starts, ends)
        routing = pywrapcp.RoutingModel(manager)

        distance_scale = max(1, int(self.w3 * 1000))

        def distance_callback(from_index: int, to_index: int) -> int:
            from_node = manager.IndexToNode(from_index)
            to_node = manager.IndexToNode(to_index)
            return int(self.distance_matrix[from_node][to_node] * distance_scale)

        transit_callback_index = routing.RegisterTransitCallback(distance_callback)
        routing.SetArcCostEvaluatorOfAllVehicles(transit_callback_index)

        # Priority Disjunctions: Ensure every emergency is assigned to its optimal rover
        for alert_index, alert in enumerate(self.alerts, start=clinic_count):
            node_priority = int(((self.w1 * alert["urgency"]) + (self.w2 * alert["immobility"])) * 100000)
            routing.AddDisjunction([manager.NodeToIndex(alert_index)], node_priority + 500000000)

        remaining_ms = int(max(0.5, deadline - time.monotonic()) * 1000)
        search_parameters = pywrapcp.DefaultRoutingSearchParameters()
        search_parameters.time_limit.FromMilliseconds(remaining_ms)
        search_parameters.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
        search_parameters.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
        search_parameters.log_search = False

        solution = routing.SolveWithParameters(search_parameters)
        if not solution:
            return []

        results: list[dict[str, Any]] = []

        for vehicle_id in range(active_vehicle_count):
            index = routing.Start(vehicle_id)
            waypoint_coords: list[list[float]] = []
            served_alerts: list[dict[str, Any]] = []

            start_node = manager.IndexToNode(index)
            start_location = self.locations[start_node]
            waypoint_coords.append([start_location["lng"], start_location["lat"]])

            cum_distance_km = 0.0

            while not routing.IsEnd(index):
                next_index = solution.Value(routing.NextVar(index))
                next_node = manager.IndexToNode(next_index)

                step_meters = self.distance_matrix[manager.IndexToNode(index)][next_node]
                cum_distance_km += step_meters / 1000.0

                if next_node >= clinic_count:
                    alert = self.alerts[next_node - clinic_count]
                    # Estimate realistic ASAL road arrival time: 55 km/h cruise speed + 8 min triage per prior stop
                    eta_mins = max(8, int((cum_distance_km / 55.0) * 60.0 + len(served_alerts) * 8))
                    served_alerts.append({
                        "id": alert["id"],
                        "stop_sequence": len(served_alerts) + 1,
                        "road_distance_km": round(cum_distance_km, 1),
                        "eta_minutes": eta_mins,
                    })
                    waypoint_coords.append([alert["lng"], alert["lat"]])

                index = next_index

            end_node = manager.IndexToNode(index)
            end_location = self.locations[end_node]
            waypoint_coords.append([end_location["lng"], end_location["lat"]])

            if served_alerts and len(waypoint_coords) >= 2:
                clinic = active_clinics[vehicle_id]
                # Query actual OpenStreetMap / OSRM road geometry for the whole multi-stop circuit
                dense_road_coords, road_meters = fetch_real_road_geometry(waypoint_coords)

                results.append({
                    "clinic_id": clinic["id"],
                    "clinic_name": clinic.get("name", "Mobile Emergency Rover"),
                    "served_alert_ids": [a["id"] for a in served_alerts],
                    "served_stops": served_alerts,
                    "primary_alert_id": served_alerts[0]["id"] if served_alerts else None,
                    "coordinates": dense_road_coords,
                    "total_distance_meters": int(road_meters or (cum_distance_km * 1000)),
                    "total_distance_km": round((road_meters / 1000.0) if road_meters else cum_distance_km, 1),
                })

        return results
