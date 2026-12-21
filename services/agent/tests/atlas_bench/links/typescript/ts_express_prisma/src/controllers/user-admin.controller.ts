import { userService } from "../services/user.service";

export default {
  remove: async (req, res) => {
    await userService.removeUser(Number(req.params.id));
    res.status(204).end();
  },
};
