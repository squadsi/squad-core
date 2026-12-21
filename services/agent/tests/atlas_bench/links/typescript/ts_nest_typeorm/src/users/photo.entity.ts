import { Entity, PrimaryGeneratedColumn, ManyToOne } from "typeorm";
import { User } from "./user.entity";

@Entity()
export class UserPhoto {
  @PrimaryGeneratedColumn()
  id: number;

  @ManyToOne(() => User, (user) => user.photos)
  user: User;
}

@Entity({ name: "audit_events" })
export class AuditEvent {
  @PrimaryGeneratedColumn()
  id: number;
}
