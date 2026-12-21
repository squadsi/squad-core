import { Injectable } from "@nestjs/common";
import { InjectRepository } from "@nestjs/typeorm";
import { DataSource, Repository } from "typeorm";
import { User } from "./user.entity";
import { AuditEvent, UserPhoto } from "./photo.entity";

@Injectable()
export class UsersService {
  constructor(
    @InjectRepository(User)
    private usersRepository: Repository<User>,
    private readonly dataSource: DataSource,
  ) {}

  findAll(): Promise<User[]> {
    return this.usersRepository.find();
  }

  async create(name: string) {
    const user = await this.usersRepository.save({ name });
    await this.dataSource.getRepository(AuditEvent).insert({});
    return user;
  }

  async remove(id: number): Promise<void> {
    await this.usersRepository.delete(id);
  }

  async withPhotos(id: number) {
    return this.usersRepository
      .createQueryBuilder("u")
      .leftJoinAndSelect("u.photos", "p")
      .where("u.id = :id", { id })
      .getOne();
  }

  async photoCount(id: number) {
    return this.dataSource.manager.count(UserPhoto, { where: { user: { id } } });
  }
}
