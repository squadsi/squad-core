import { Controller, Delete, Get, Param, Post, Body } from "@nestjs/common";
import { UsersService } from "./users.service";

@Controller("users")
export class UsersController {
  constructor(private readonly usersService: UsersService) {}

  @Get()
  findAll() {
    return this.usersService.findAll();
  }

  @Post()
  create(@Body() body: { name: string }) {
    return this.usersService.create(body.name);
  }

  @Delete(":id")
  remove(@Param("id") id: string) {
    return this.usersService.remove(+id);
  }

  @Get(":id")
  one(@Param("id") id: string) {
    return this.usersService.withPhotos(+id);
  }

  @Get(":id/photos/count")
  photos(@Param("id") id: string) {
    return this.usersService.photoCount(+id);
  }

  @Get("version")
  version() {
    return { v: 1 };
  }
}
