import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import services, worker
from app.db import Base
from app.models import Order
from app.ozon import OzonClient, OzonError


class ShippingTests(unittest.TestCase):
    def setUp(self):
        self.client = OzonClient("test", "test")

    def test_packages(self):
        for products, skus in [([(1, 1)], [1]), ([(1, 2), (2, 1)], [1, 1, 2])]:
            with patch.object(self.client, "_post", return_value={"result": ["a"]}) as post:
                self.client.ship_posting("a", products)
                post.assert_called_once_with("/v4/posting/fbs/ship", {
                    "posting_number": "a",
                    "packages": [{"products": [{"product_id": sku, "quantity": 1}]} for sku in skus],
                    "with": {"additional_data": False},
                })

    def test_bad_quantity(self):
        with patch.object(self.client, "_post") as post, self.assertRaises(OzonError):
            self.client.ship_posting("a", [(1, 1), (2, 0)])
        post.assert_not_called()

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
            with patch.object(self.client, "_post", return_value={"result": []}):
                with self.assertRaises(services.ShipError):
                    services.ship_order(db, cfg, order)
                self.assertEqual(order.ozon_status, "awaiting_packaging")
            with patch.object(self.client, "_post", return_value={"result": ["a", "b"]}):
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
