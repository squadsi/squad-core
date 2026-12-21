const express = require("express");
const orders = require("./controllers/orders");

const router = express.Router();
router.get("/orders", orders.list);
router.post("/orders", orders.create);
router.put("/orders/:id/paid", orders.markPaid);
router.get("/orders/:id/invoice", orders.invoice);
router.post("/orders/:id/invoice", orders.addInvoice);
router.get("/orders/:id/legacy", orders.legacy);
router.get("/ping", (req, res) => res.send("pong"));

module.exports = router;
