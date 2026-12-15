import unittest
from unittest.mock import Mock, call, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import services, worker
from app.db import Base
from app.models import Order
from app.ozon import OzonClient


class ShippingTests(unittest.TestCase):
    def setUp(self):
        self.client = OzonClient("test", "test")

    def test_live_packages(self):
        for skus in ([1], [1, 1, 1], [1, 1, 2]):
            numbers = [f"1234-44-{i+1}" for i in range(len(skus))]
            order = Order(posting_number=numbers[0], ozon_status="awaiting_packaging",
                          raw={"products": [{"sku": 99, "quantity": 1}]})
            posting = {"status": "awaiting_packaging", "products": [
                {"sku": str(k), "quantity": skus.count(k)} for k in sorted(set(skus))]}
            with (patch.object(services, "ozon_client", return_value=self.client),
                  patch.object(self.client, "_post", side_effect=[{"result": posting}, {"result": numbers}]) as post):
                services.ship_order(Mock(), {}, order)
                self.assertEqual(post.call_args_list, [
                    call("/v3/posting/fbs/get", {"posting_number": numbers[0], "with": {}}),
                    call("/v4/posting/fbs/ship", {
                        "posting_number": numbers[0],
                        "packages": [{"products": [{"product_id": sku, "quantity": 1}]} for sku in skus],
                        "with": {"additional_data": False},
                    })])
                self.assertEqual(list(order.split_postings or [order.posting_number]), numbers)

    def test_blocked(self):
        for fields in ({"status": "cancelled"}, {"status": "awaiting_deliver"},
                       {"requirements": {"products_requiring_weight": [1]}},
                       {"products": [{"sku": 1, "quantity": 0}]}):
            order = Order(posting_number="a", ozon_status="awaiting_packaging")
            posting = {"status": "awaiting_packaging", "products": [{"sku": 1, "quantity": 2}], **fields}
            with (patch.object(services, "ozon_client", return_value=self.client),
                  patch.object(self.client, "_post", return_value=posting) as post):
                with self.assertRaises(services.ShipError):
                    services.ship_order(Mock(), {}, order)
                post.assert_called_once_with("/v3/posting/fbs/get", {"posting_number": "a", "with": {}})

    def test_split_sync_preserves_order(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        sessions = sessionmaker(engine)
        cfg = {"ozon": {}}
        with patch.object(services, "ozon_client", return_value=self.client), sessions() as db:
            order = Order(posting_number="a", quantity=2, ozon_status="awaiting_packaging",
                          raw={"products": [{"sku": "1", "quantity": 2}]})
            db.add(order)
            db.commit()
            live = {"result": {"status": "awaiting_packaging", **order.raw}}
            with patch.object(self.client, "_post", side_effect=[live, {"result": ["a"]}]):
                with self.assertRaises(services.ShipError):
                    services.ship_order(db, cfg, order)
                self.assertEqual(order.ozon_status, "awaiting_packaging")
            with patch.object(self.client, "_post", side_effect=[live, {"result": ["a", "b"]}]):
                services.ship_order(db, cfg, order)
            page = {"has_next": False, "postings": [
                {"posting_number": n, "status": "delivering", "products": [{"sku": 1, "quantity": 1}]}
                for n in ("b", "a")]}
            with (patch.object(worker, "SessionLocal", sessions), patch.object(worker, "relink_chats"),
                  patch.object(worker, "start_order_chats"),
                  patch.object(self.client, "fbs_postings", return_value=page)):
                worker.sync_orders(cfg)
            db.expire_all()
            synced = db.query(Order).one()
            self.assertEqual(synced.quantity, 2)
            self.assertEqual(synced.split_postings, {"a": "delivering", "b": "delivering"})
            self.assertEqual(synced.ozon_status, "delivering")
