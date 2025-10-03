const hre = require("hardhat");

async function main() {
  const [deployer] = await hre.ethers.getSigners();
  console.log("Deploying with:", deployer.address);

  const DeFiArbitrageBot = await hre.ethers.getContractFactory("DeFiArbitrageBot");
  const bot = await DeFiArbitrageBot.deploy();
  await bot.deployed();

  console.log("DeFiArbitrageBot deployed to:", bot.address);
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});