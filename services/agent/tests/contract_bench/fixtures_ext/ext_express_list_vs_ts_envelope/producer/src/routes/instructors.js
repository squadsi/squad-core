const express = require('express');
const router = express.Router();
const { Instructor } = require('../models');

router.get('/api/instructors', async (req, res) => {
  const rows = await Instructor.findAll({ order: [['name', 'ASC']] });
  res.json(rows);
});

module.exports = router;
