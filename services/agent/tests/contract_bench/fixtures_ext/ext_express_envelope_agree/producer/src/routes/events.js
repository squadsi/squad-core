const router = require('express').Router();

router.get('/api/events', async (req, res) => {
  const events = await Event.findAll();
  res.json({ success: true, data: events });
});

module.exports = router;
