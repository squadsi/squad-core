const { Sequelize, DataTypes, Model } = require("sequelize");
const sequelize = new Sequelize(process.env.DATABASE_URL);

class Customer extends Model {}
Customer.init({ name: DataTypes.STRING }, { sequelize, tableName: "customers" });

const Order = sequelize.define("Order", { total: DataTypes.DECIMAL }, { tableName: "orders" });
Order.belongsTo(Customer);

module.exports = { sequelize, Customer, Order };
