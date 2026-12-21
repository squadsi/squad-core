const express = require("express");
const routes = require("./routes");

const app = express();
app.use("/v1", routes);
app.listen(3000);
