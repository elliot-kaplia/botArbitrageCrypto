import telebot
import threading
import time
from web3 import Web3
"""Bot d'arbitrage : compatibilité Web3.py v5/v6 pour middleware POA."""
try:
    # Web3.py v5 style
    from web3.middleware import geth_poa_middleware  # type: ignore
    _POA_MIDDLEWARE = geth_poa_middleware
except ImportError:  # pragma: no cover
    try:
        # Web3.py v6: nom différent (ExtraDataToPOAMiddleware)
        from web3.middleware import ExtraDataToPOAMiddleware  # type: ignore
        _POA_MIDDLEWARE = ExtraDataToPOAMiddleware
    except ImportError:
        _POA_MIDDLEWARE = None
import json
import os
from dotenv import load_dotenv

# Compat helper for SignedTransaction (web3.py v5 vs v6)
def get_signed_raw_bytes(signed_tx):
    if hasattr(signed_tx, 'rawTransaction'):
        return signed_tx.rawTransaction
    if isinstance(signed_tx, (bytes, bytearray)):
        return signed_tx
    # v6 SignedTransaction dataclass: has attribute 'raw_transaction'
    if hasattr(signed_tx, 'raw_transaction'):
        return signed_tx.raw_transaction  # type: ignore
    raise AttributeError('Unsupported signed transaction object; cannot extract raw bytes')

# Charger .env
load_dotenv()

# Config
TELEGRAM_TOKEN = os.getenv('TELEGRAM_TOKEN')  # De @BotFather
CHAT_ID = os.getenv('CHAT_ID')  # De @userinfobot
SEPOLIA_URL = os.getenv('SEPOLIA_URL')  # Infura/Alchemy
PRIVATE_KEY = os.getenv('PRIVATE_KEY')  # Même wallet que Hardhat
CONTRACT_ADDRESS = os.getenv('CONTRACT_ADDRESS')  # Après déploiement
ARBITRAGE_AMOUNT = Web3.to_wei(100, 'ether')  # 100 DAI test
SEUIL_DIFF = 0.005  # 0.5% diff min (price ratio diff)
SLIPPAGE_BPS = int(os.getenv('SLIPPAGE_BPS', '300'))  # 300 = 3%
MIN_PROFIT_WEI = int(os.getenv('MIN_PROFIT_WEI', str(Web3.to_wei(0.2, 'ether'))))  # Minimum profit in tokenA units (DAI assuming 18 decimals)
GAS_PRICE = Web3.to_wei(os.getenv('GAS_PRICE_GWEI', '2'), 'gwei')
GAS_LIMIT = int(os.getenv('GAS_LIMIT', '100000'))
# Adresse WETH correcte avec checksum (ou récupérée depuis le contrat ensuite)
RAW_WETH_ADDRESS = "0xb16F35c0Ae2912430DAc15764477E179D9B9EbEa"  # lower, we will checksum
try:
    WETH_SEPOLIA = Web3.to_checksum_address(RAW_WETH_ADDRESS)
except Exception:
    WETH_SEPOLIA = RAW_WETH_ADDRESS  # fallback

# Charger ABI depuis Hardhat
with open('artifacts/contracts/DeFiArbitrageBot.sol/DeFiArbitrageBot.json') as f:
    contract_data = json.load(f)
ABI = contract_data['abi']

# Setup Web3
w3 = Web3(Web3.HTTPProvider(SEPOLIA_URL))
if _POA_MIDDLEWARE:
    # Certaines versions de Web3 attendent la fonction, d'autres la classe directement
    try:
        w3.middleware_onion.inject(_POA_MIDDLEWARE, layer=0)
    except Exception:
        # Si injection échoue, on ignore (Sepolia fonctionne souvent sans maintenant)
        pass
    
def _validate_env():
    missing = []
    for k in ["TELEGRAM_TOKEN", "CHAT_ID", "SEPOLIA_URL", "PRIVATE_KEY", "CONTRACT_ADDRESS"]:
        if not globals()[k]:
            missing.append(k)
    if missing:
        print(f"[CONFIG] Variables .env manquantes: {', '.join(missing)}")
    else:
        print("[CONFIG] Variables d'environnement OK")

_validate_env()

if not w3.is_connected():
    print(f"[NETWORK] Impossible de se connecter au noeud: {SEPOLIA_URL}. Vérifiez que l'URL est correcte ou qu'un node local tourne (npx hardhat node).")
else:
    try:
        chain_id = w3.eth.chain_id
        print(f"[NETWORK] Connecté au chainId={chain_id}")
    except Exception as e:
        print(f"[NETWORK] Connecté mais impossible de lire chainId: {e}")
account = w3.eth.account.from_key(PRIVATE_KEY)
contract = w3.eth.contract(address=CONTRACT_ADDRESS, abi=ABI)

# Router ABIs (minimal for getAmountsOut)
ROUTER_MIN_ABI = [
    {
        "inputs": [
            {"internalType": "uint256", "name": "amountIn", "type": "uint256"},
            {"internalType": "address[]", "name": "path", "type": "address[]"}
        ],
        "name": "getAmountsOut",
        "outputs": [
            {"internalType": "uint256[]", "name": "", "type": "uint256[]"}
        ],
        "stateMutability": "view",
        "type": "function"
    }
]

def get_router_addresses():
    try:
        dex1 = contract.functions.dex1Router().call()
        dex2 = contract.functions.dex2Router().call()
        return dex1, dex2
    except Exception:
        return None, None

def compute_expected(amount_in):
    try:
        tokenA = contract.functions.tokenA().call()
        tokenB = contract.functions.tokenB().call()
        dex1, dex2 = get_router_addresses()
        if not dex1 or not dex2:
            return None
        r1 = w3.eth.contract(address=dex1, abi=ROUTER_MIN_ABI)
        r2 = w3.eth.contract(address=dex2, abi=ROUTER_MIN_ABI)
        out1 = r1.functions.getAmountsOut(amount_in, [tokenA, tokenB]).call()[1]
        out2 = r2.functions.getAmountsOut(out1, [tokenB, tokenA]).call()[1]
        return out1, out2
    except Exception:
        return None

# Helpers diagnostics
def is_contract(addr: str) -> bool:
    try:
        code = w3.eth.get_code(addr)
        return code not in (b"", b"0x", None) and len(code) > 2
    except Exception:
        return False

def safe_erc20_balance(token_addr: str, owner_addr: str) -> int:
    if not is_contract(token_addr):
        return 0
    erc20_min_abi = [
        {"constant": True, "inputs": [{"name": "acct", "type": "address"}], "name": "balanceOf", "outputs": [{"name": "","type": "uint256"}], "type": "function"}
    ]
    try:
        c = w3.eth.contract(address=token_addr, abi=erc20_min_abi)
        return c.functions.balanceOf(owner_addr).call()
    except Exception:
        return 0

# Bot Telegram
bot = telebot.TeleBot(TELEGRAM_TOKEN)

# Variables globales
monitoring = False
thread = None

weth_abi = [
    {
        "inputs": [],
        "name": "deposit",
        "outputs": [],
        "stateMutability": "payable",
        "type": "function"
    },
    {
        "inputs": [{"internalType": "address","name": "account","type": "address"}],
        "name": "balanceOf",
        "outputs": [{"internalType": "uint256","name": "","type": "uint256"}],
        "stateMutability": "view",
        "type": "function"
    }
]

def _init_weth_contract():
    # Essayer de prendre tokenB du contrat pour éviter divergence
    try:
        onchain_weth = contract.functions.tokenB().call()
        return w3.eth.contract(address=Web3.to_checksum_address(onchain_weth), abi=weth_abi)
    except Exception:
        return w3.eth.contract(address=WETH_SEPOLIA, abi=weth_abi)

weth_contract = _init_weth_contract()



@bot.message_handler(commands=['start'])
def start(message):
    bot.reply_to(message, "Bot DeFi Arbitrage prêt ! Commandes: /monitor, /stop, /status")

@bot.message_handler(commands=['help'])
def help_cmd(message):
    bot.reply_to(message, (
        "Commandes disponibles:\n"
        "/start - Infos rapide\n"
        "/help - Cette aide\n"
        "/monitor - Démarrer monitoring (diff prix)\n"
        "/stop - Stop monitoring\n"
        "/status - Statut monitoring\n"
        "/health - Statut node\n"
        "/balance - Soldes ETH & WETH\n"
        "/wrap <amountETH> - Wrap une quantité d'ETH en WETH (ex: /wrap 0.25)\n"
        "/arb [amount] - Lance arbitrage manuel avec montant (par défaut config ARBITRAGE_AMOUNT). Ex: /arb 50 (si tokenA a 18 décimales => 50 * 1e18)\n"
        "/setweth <addr> - Changer adresse WETH locale côté bot\n"
        "/debug - Infos internes\n"
    ))

@bot.message_handler(commands=['monitor'])
def start_monitor(message):
    global monitoring, thread
    if not monitoring:
        monitoring = True
        thread = threading.Thread(target=monitor_loop)
        thread.start()
        bot.reply_to(message, "Monitoring démarré !")
    else:
        bot.reply_to(message, "Déjà en monitoring.")

@bot.message_handler(commands=['stop'])
def stop_monitor(message):
    global monitoring
    monitoring = False
    bot.reply_to(message, "Monitoring arrêté.")

@bot.message_handler(commands=['status'])
def status(message):
    bot.reply_to(message, f"Monitoring: {'Actif' if monitoring else 'Inactif'}")

@bot.message_handler(commands=['health'])
def health(message):
    conn = w3.is_connected()
    try:
        cid = w3.eth.chain_id if conn else 'N/A'
    except Exception:
        cid = 'Erreur'
    bot.reply_to(message, f"Connexion node: {'OK' if conn else 'KO'} | chainId: {cid} | URL: {SEPOLIA_URL}")

@bot.message_handler(commands=['balance'])
def balance(message):
    try:
        eth_balance = w3.eth.get_balance(account.address) / 1e18
    except Exception as e:
        bot.reply_to(message, f"Erreur node: {e}")
        return
    onchain_weth = contract.functions.tokenB().call()
    raw_weth_balance = safe_erc20_balance(onchain_weth, account.address)
    note = "(adresse WETH suspecte: pas de code)" if raw_weth_balance == 0 and not is_contract(onchain_weth) else ""
    bot.reply_to(message, f"Solde ETH: {eth_balance:.6f}, WETH(tokenB): {raw_weth_balance/1e18:.6f} {note}\nWETH addr: {onchain_weth}")


def wrap_eth(amount_eth):
    try:
        tx = weth_contract.functions.deposit().build_transaction({
            'from': account.address,
            'value': Web3.to_wei(amount_eth, 'ether'),  # combien d’ETH tu veux wrap
            'gas': 120000,
            'gasPrice': GAS_PRICE,
            'nonce': w3.eth.get_transaction_count(account.address),
        })
        signed_tx = w3.eth.account.sign_transaction(tx, PRIVATE_KEY)
        tx_hash = w3.eth.send_raw_transaction(get_signed_raw_bytes(signed_tx))
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash)
        if receipt.status == 1:
            bot.send_message(CHAT_ID, f"{amount_eth} SepoliaETH → WETH wrap réussi ! Hash: {tx_hash.hex()}")
        else:
            bot.send_message(CHAT_ID, "Wrap échoué.")
    except Exception as e:
        bot.send_message(CHAT_ID, f"Erreur wrap: {str(e)}")

@bot.message_handler(commands=['wrap'])
def wrap_cmd(message):
    parts = message.text.split()
    if len(parts) != 2:
        bot.reply_to(message, "Usage: /wrap <amountETH>")
        return
    try:
        amt = float(parts[1])
        if amt <= 0:
            raise ValueError
    except ValueError:
        bot.reply_to(message, "Montant invalide")
        return
    wrap_eth(amt)

def _do_manual_arbitrage(amount_in_wei: int):
    exp = compute_expected(amount_in_wei)
    if not exp:
        bot.send_message(CHAT_ID, "Impossible de calculer getAmountsOut (pairs inexistants ou revert).")
        return
    out1, out2 = exp
    minOutFirst = out1 * (10_000 - SLIPPAGE_BPS) // 10_000
    minOutSecond = out2 * (10_000 - SLIPPAGE_BPS) // 10_000
    minProfit = max(MIN_PROFIT_WEI, out2 - amount_in_wei)
    try:
        tx = contract.functions.manualArbitrage(
            amount_in_wei,
            minOutFirst,
            minOutSecond,
            minProfit
        ).build_transaction({
            'from': account.address,
            'gas': GAS_LIMIT,
            'gasPrice': GAS_PRICE,
            'nonce': w3.eth.get_transaction_count(account.address),
        })
        signed_tx = w3.eth.account.sign_transaction(tx, PRIVATE_KEY)
        tx_hash = w3.eth.send_raw_transaction(get_signed_raw_bytes(signed_tx))
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash)
        if receipt.status == 1:
            bot.send_message(CHAT_ID, f"Arbitrage manuel TX: {tx_hash.hex()}\namountIn={amount_in_wei} minOut1={minOutFirst} minOut2={minOutSecond} minProfit={minProfit}")
        else:
            bot.send_message(CHAT_ID, "Arbitrage revert (status=0)")
    except Exception as e:
        bot.send_message(CHAT_ID, f"Erreur arbitrage: {e}")

@bot.message_handler(commands=['arb'])
def arb_cmd(message):
    parts = message.text.split()
    if len(parts) == 1:
        _do_manual_arbitrage(ARBITRAGE_AMOUNT)
        return
    # l'utilisateur fournit un montant lisible (ex: 50 = 50 tokenA)
    try:
        human_amount = parts[1]
        if human_amount.lower().endswith('e18'):
            # Permet d'accepter directement une valeur wei style 50e18
            base = human_amount[:-3]
            amt_tokens = float(base)
            amount_wei = int(amt_tokens * 1e18)
        else:
            amt_tokens = float(human_amount)
            amount_wei = int(amt_tokens * 1e18)  # suppose 18 décimales
        if amount_wei <= 0:
            raise ValueError
    except ValueError:
        bot.reply_to(message, "Usage: /arb <amountTokenA> (ex: /arb 50) ou /arb pour valeur par défaut")
        return
    _do_manual_arbitrage(amount_wei)



def monitor_loop():
    while monitoring:
        try:
            # Vérifier différence de prix via contrat
            diff = contract.functions.getPriceDifference().call() / 1e18  # Ajustez decimals
            if diff > SEUIL_DIFF:
                bot.send_message(CHAT_ID, f"Opportunité détectée ! Diff: {diff:.4f}. Trigger arbitrage...")
                trigger_arbitrage()
            else:
                print(f"Pas d'opportunité, diff: {diff:.4f}")
        except Exception as e:
            bot.send_message(CHAT_ID, f"Erreur: {str(e)}")
        time.sleep(10)  # Intervalle

def trigger_arbitrage():
    try:
        exp = compute_expected(ARBITRAGE_AMOUNT)
        if not exp:
            bot.send_message(CHAT_ID, "Impossible de calculer getAmountsOut (pairs inexistants ou revert).")
            return
        out1, out2 = exp
        minOutFirst = out1 * (10_000 - SLIPPAGE_BPS) // 10_000
        minOutSecond = out2 * (10_000 - SLIPPAGE_BPS) // 10_000
        minProfit = max(MIN_PROFIT_WEI, out2 - ARBITRAGE_AMOUNT)
        tx = contract.functions.manualArbitrage(
            ARBITRAGE_AMOUNT,
            minOutFirst,
            minOutSecond,
            minProfit
        ).build_transaction({
            'from': account.address,
            'gas': GAS_LIMIT,
            'gasPrice': GAS_PRICE,
            'nonce': w3.eth.get_transaction_count(account.address),
        })
        signed_tx = w3.eth.account.sign_transaction(tx, PRIVATE_KEY)
        tx_hash = w3.eth.send_raw_transaction(get_signed_raw_bytes(signed_tx))
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash)
        if receipt.status == 1:
            bot.send_message(CHAT_ID, f"Arbitrage manuel envoyé ! Hash: {tx_hash.hex()}\nminOut1={minOutFirst} minOut2={minOutSecond} minProfit={minProfit}")
        else:
            bot.send_message(CHAT_ID, "Échec arbitrage (status=0)")
    except Exception as e:
        bot.send_message(CHAT_ID, f"Erreur manual arbitrage: {str(e)}")

@bot.message_handler(commands=['setweth'])
def set_weth(message):
    parts = message.text.split()
    if len(parts) != 2:
        bot.reply_to(message, "Usage: /setweth <adresseWETH>")
        return
    addr = parts[1]
    try:
        checksum = Web3.to_checksum_address(addr)
    except Exception:
        bot.reply_to(message, "Adresse invalide")
        return
    global weth_contract
    try:
        # Vérifier code
        if not is_contract(checksum):
            bot.reply_to(message, "Attention: aucune bytecode à cette adresse.")
        weth_contract = w3.eth.contract(address=checksum, abi=weth_abi)
        bot.reply_to(message, f"WETH mis à jour: {checksum}")
    except Exception as e:
        bot.reply_to(message, f"Erreur setWETH: {e}")

@bot.message_handler(commands=['debug'])
def debug_info(message):
    dex1, dex2 = get_router_addresses()
    tokenA = contract.functions.tokenA().call()
    tokenB = contract.functions.tokenB().call()
    data = [
        f"Node connected: {w3.is_connected()}",
        f"dex1: {dex1}",
        f"dex2: {dex2}",
        f"tokenA: {tokenA}",
        f"tokenB: {tokenB}",
        f"tokenB has code: {is_contract(tokenB)}",
    ]
    bot.reply_to(message, "\n".join(data))

# Lancer bot
if __name__ == '__main__':
    bot.polling(none_stop=True)