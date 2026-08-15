import math
import os
from typing import Any

import requests
from ortools.constraint_solver import pywrapcp, routing_enums_pb2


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

    def _fetch_real_world_matrix(self):
        """Fetches the full driving distance matrix from OpenRouteService when configured."""
        if not self.api_key or not self.locations:
            print("WARNING: No ORS_API_KEY found. Falling back to haversine distances.")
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
            response = requests.post(url, headers=headers, json=payload, timeout=3.0)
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
            print(f"Matrix API connection failed: {error}")
            self.distance_matrix = self._fallback_distance_matrix()

    def solve(self) -> list[dict[str, Any]]:
        self._fetch_real_world_matrix()

        if not self.clinics or not self.alerts:
            return []

        clinic_count = len(self.clinics)
        alert_count = len(self.alerts)
        node_count = len(self.locations)
        vehicle_count = len(self.clinics)
        starts = list(range(clinic_count))
        ends = list(range(clinic_count))

        manager = pywrapcp.RoutingIndexManager(node_count, vehicle_count, starts, ends)
        routing = pywrapcp.RoutingModel(manager)

        distance_scale = max(1, int(self.w3 * 1000))

        def distance_callback(from_index: int, to_index: int) -> int:
            from_node = manager.IndexToNode(from_index)
            to_node = manager.IndexToNode(to_index)
            return int(self.distance_matrix[from_node][to_node] * distance_scale)

        transit_callback_index = routing.RegisterTransitCallback(distance_callback)
        routing.SetArcCostEvaluatorOfAllVehicles(transit_callback_index)

        # Encourage the solver to keep higher-priority alerts on the active plan.
        for alert_index, alert in enumerate(self.alerts, start=clinic_count):
            node_priority = int(((self.w1 * alert["urgency"]) + (self.w2 * alert["immobility"])) * 100000)
            routing.AddDisjunction([manager.NodeToIndex(alert_index)], node_priority + 1000000)

        search_parameters = pywrapcp.DefaultRoutingSearchParameters()
        search_parameters.time_limit.FromSeconds(5)
        search_parameters.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
        search_parameters.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
        search_parameters.log_search = False

        solution = routing.SolveWithParameters(search_parameters)
        if not solution:
            return []

        results: list[dict[str, Any]] = []

        for vehicle_id in range(vehicle_count):
            index = routing.Start(vehicle_id)
            route_coordinates: list[list[float]] = []
            served_alert_ids: list[int] = []
            total_distance_meters = 0

            start_node = manager.IndexToNode(index)
            start_location = self.locations[start_node]
            route_coordinates.append([start_location["lng"], start_location["lat"]])

            while not routing.IsEnd(index):
                next_index = solution.Value(routing.NextVar(index))
                next_node = manager.IndexToNode(next_index)
                total_distance_meters += self.distance_matrix[manager.IndexToNode(index)][next_node]

                if next_node >= clinic_count:
                    alert = self.alerts[next_node - clinic_count]
                    served_alert_ids.append(alert["id"])
                    route_coordinates.append([alert["lng"], alert["lat"]])

                index = next_index

            end_node = manager.IndexToNode(index)
            end_location = self.locations[end_node]
            route_coordinates.append([end_location["lng"], end_location["lat"]])

            if served_alert_ids and len(route_coordinates) > 1:
                results.append({
                    "clinic_id": self.clinics[vehicle_id]["id"],
                    "served_alert_ids": served_alert_ids,
                    "primary_alert_id": served_alert_ids[0] if served_alert_ids else None,
                    "coordinates": route_coordinates,
                    "total_distance_meters": total_distance_meters,
                })

        return results