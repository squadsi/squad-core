import { Body, Controller, Delete, Get, Param, Post, Put } from '@nestjs/common';

@Controller('cats')
export class CatsController {
  constructor(private readonly cats: CatsService) {}

  @Get()
  findAll() { return this.cats.findAll(); }

  @Get(':id')
  findOne(@Param('id') id: string) { return this.cats.findOne(id); }

  @Post()
  create(@Body() dto: CreateCatDto) { return this.cats.create(dto); }

  @Put(':id')
  update(@Param('id') id: string, @Body() dto: UpdateCatDto) { return {}; }

  @Delete(':id')
  remove(@Param('id') id: string) { return {}; }
}
