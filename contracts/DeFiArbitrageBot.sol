// SPDX-License-Identifier: UNLICENSED
pragma solidity ^0.8.20;

import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@uniswap/v2-periphery/contracts/interfaces/IUniswapV2Router02.sol";
import "@uniswap/v2-core/contracts/interfaces/IUniswapV2Pair.sol";
import "@uniswap/v2-core/contracts/interfaces/IUniswapV2Factory.sol";

interface IWETH {
    function deposit() external payable;
    function withdraw(uint256) external;
    function approve(address, uint256) external returns (bool);
    function transfer(address, uint256) external returns (bool);
    function balanceOf(address) external view returns (uint256);
}

contract DeFiArbitrageBot {
    address public owner;
    IUniswapV2Router02 public dex1Router; // DEX principal (ex: Uniswap)
    IUniswapV2Router02 public dex2Router; // DEX secondaire (ex: Sushiswap)
    address public tokenA; // Ex: DAI
    address public tokenB; // Ex: WETH

    // Adresses Sepolia (à vérifier selon votre environnement)
    address constant UNISWAP_ROUTER = 0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D;
    address constant SUSHISWAP_ROUTER = 0xeaBcE3E74EF41FB40024a21Cc2ee2F5dDc615791; // Exemple / fork
    address constant DAI_SEPOLIA = 0xFf34B3d4aeE8ddCd6F9AfFFB6Cf9c59150D8a802;
    address constant WETH_SEPOLIA = 0xb16F35c0Ae2912430DAc15764477E179D9B9EbEa;

    event ManualArbitrageExecuted(uint256 amountIn, uint256 finalAmount, uint256 profit);

    constructor() {
        owner = msg.sender;
        dex1Router = IUniswapV2Router02(UNISWAP_ROUTER);
        dex2Router = IUniswapV2Router02(SUSHISWAP_ROUTER);
        tokenA = DAI_SEPOLIA;
        tokenB = WETH_SEPOLIA;
    }

    // Dépôt de ETH -> WETH (si tokenB est WETH)
    function depositWETH() external payable onlyOwner {
        require(tokenB != address(0), "TokenB unset");
        require(msg.value > 0, "No ETH sent");
        IWETH(tokenB).deposit{value: msg.value}();
    }

    // Arbitrage manuel utilisant les fonds détenus par le contrat (ou fournis via transferFrom si insuffisant)
    // minOutFirst / minOutSecond protègent contre la slippage sur chaque swap
    // minProfit garantit un seuil de rentabilité (en tokenA)
    function manualArbitrage(
        uint256 amountIn,
        uint256 minOutFirst,
        uint256 minOutSecond,
        uint256 minProfit
    ) external onlyOwner {
        require(amountIn > 0, "amountIn=0");

        // Si le contrat ne détient pas assez de tokenA, on tente de pull depuis l'owner
        uint256 balanceA = IERC20(tokenA).balanceOf(address(this));
        if (balanceA < amountIn) {
            uint256 missing = amountIn - balanceA;
            IERC20(tokenA).transferFrom(owner, address(this), missing); // nécessite approval préalable
        }

        // 1er swap: tokenA -> tokenB sur dex1
        IERC20(tokenA).approve(address(dex1Router), amountIn);
        address[] memory path1 = new address[](2);
        path1[0] = tokenA;
        path1[1] = tokenB;
        uint[] memory amounts1 = dex1Router.swapExactTokensForTokens(
            amountIn,
            minOutFirst,
            path1,
            address(this),
            block.timestamp + 300
        );
        uint256 acquiredB = amounts1[amounts1.length - 1];

        // 2e swap: tokenB -> tokenA sur dex2
        IERC20(tokenB).approve(address(dex2Router), acquiredB);
        address[] memory path2 = new address[](2);
        path2[0] = tokenB;
        path2[1] = tokenA;
        uint[] memory amounts2 = dex2Router.swapExactTokensForTokens(
            acquiredB,
            minOutSecond,
            path2,
            address(this),
            block.timestamp + 300
        );
        uint256 finalAmount = amounts2[amounts2.length - 1];

        require(finalAmount >= amountIn + minProfit, "Profit too low");

        uint256 profit = finalAmount - amountIn;
        IERC20(tokenA).transfer(owner, profit); // envoie uniquement le profit

        emit ManualArbitrageExecuted(amountIn, finalAmount, profit);
    }

    // Fonction pour checker opportunité off-chain (mais appelée on-chain si besoin)
    function getPriceDifference() public view returns (uint256) {
        // Retrieve factory addresses and then pairs (cast to factory interface)
        address factory1 = dex1Router.factory();
        address factory2 = dex2Router.factory();

        address pair1 = IUniswapV2Factory(factory1).getPair(tokenA, tokenB);
        address pair2 = IUniswapV2Factory(factory2).getPair(tokenA, tokenB);

        if (pair1 == address(0) || pair2 == address(0)) {
            return 0; // One of the pairs not deployed
        }

        (uint reserveA1, uint reserveB1,) = IUniswapV2Pair(pair1).getReserves();
        (uint reserveA2, uint reserveB2,) = IUniswapV2Pair(pair2).getReserves();

        // Avoid division by zero
        if (reserveA1 == 0 || reserveA2 == 0) {
            return 0;
        }

        uint price1 = reserveB1 * 1e18 / reserveA1; // Scaled price (tokenB per tokenA)
        uint price2 = reserveB2 * 1e18 / reserveA2;

        return price1 > price2 ? price1 - price2 : price2 - price1;
    }

    function withdraw(address token) external onlyOwner {
        IERC20(token).transfer(owner, IERC20(token).balanceOf(address(this)));
    }

    function withdrawETH(uint256 amount) external onlyOwner {
        payable(owner).transfer(amount);
    }

    // Permet de changer les adresses si besoin (sécurité: seulement owner)
    function setRouters(address _dex1, address _dex2) external onlyOwner {
        require(_dex1 != address(0) && _dex2 != address(0), "Zero addr");
        dex1Router = IUniswapV2Router02(_dex1);
        dex2Router = IUniswapV2Router02(_dex2);
    }

    function setTokens(address _tokenA, address _tokenB) external onlyOwner {
        require(_tokenA != address(0) && _tokenB != address(0), "Zero addr");
        tokenA = _tokenA;
        tokenB = _tokenB;
    }

    modifier onlyOwner() {
        require(msg.sender == owner, "Not owner");
        _;
    }

    // Recevoir ETH (pour wrapper en WETH ensuite)
    receive() external payable {}
}