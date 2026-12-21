const { Order, Customer } = require("../models");
const db = require("../db/knex");
const pool = require("../db/pool");

async function list(req, res) {
  const orders = await Order.findAll({ include: [Customer] });
  res.json(orders);
}

async function create(req, res) {
  const order = await Order.create(req.body);
  res.status(201).json(order);
}

async function markPaid(req, res) {
  const order = await Order.findByPk(req.params.id);
  order.paid = true;
  await order.save();
  res.json(order);
}

async function invoice(req, res) {
  const inv = await db("invoices").where({ order_id: req.params.id }).first();
  res.json(inv);
}

async function addInvoice(req, res) {
  await db("invoices").insert({ order_id: req.params.id });
  res.status(201).end();
}

async function legacy(req, res) {
  const { rows } = await pool.query(
    "SELECT r.* FROM legacy_reports r WHERE r.order_id = $1",
    [req.params.id],
  );
  res.json(rows);
}

module.exports = { list, create, markPaid, invoice, addInvoice, legacy };
