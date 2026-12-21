const express = require('express');
const router = express.Router();

router.post('/api/short-courses', async (req, res) => {
  res.json([]);
});

module.exports = router;
