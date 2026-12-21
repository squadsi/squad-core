import express from "express";
import userRouter from "./routes/users";

const app = express();
app.use(express.json());
app.use("/api/users", userRouter);
app.get("/health", (req, res) => res.json({ ok: true }));

export default app;
