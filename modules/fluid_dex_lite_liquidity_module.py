from __future__ import annotations

from templates.liquidity_module import LiquidityModule, Token
from typing import Dict, Optional, Tuple
from decimal import Decimal
from modules.utils.math import SafeMath
import time

# Constants matching the Solidity contract - computed for transparency
TOKENS_DECIMALS_PRECISION = 9
TWO_DECIMALS = 10**2          # 100 (2 decimal places precision for percentages)
FOUR_DECIMALS = 10**4         # 10,000 (4 decimal places precision)
SIX_DECIMALS = 10**6          # 1,000,000 (6 decimal places precision) 
PRICE_PRECISION = 10**27      # 1e27 (27 decimal places for price precision)
MINIMUM_LIQUIDITY_SWAP = 10**4  # 10,000 (minimum liquidity swap threshold)

# Bit masks for state extraction - computed to avoid hardcoded magic numbers
# Pattern: X{n} = (1 << n) - 1 creates a mask with n bits set to 1
# Example: X5 = (1 << 5) - 1 = 32 - 1 = 31 = 0b11111 (5 ones)
X1 = (1 << 1) - 1    # 1 bit: 1 (0b1)
X2 = (1 << 2) - 1    # 2 bits: 3 (0b11)
X5 = (1 << 5) - 1    # 5 bits: 31 (0b11111)
X7 = (1 << 7) - 1    # 7 bits: 127 (0b1111111)
X13 = (1 << 13) - 1  # 13 bits: 8191
X14 = (1 << 14) - 1  # 14 bits: 16383
X19 = (1 << 19) - 1  # 19 bits: 524287
X20 = (1 << 20) - 1  # 20 bits: 1048575
X24 = (1 << 24) - 1  # 24 bits: 16777215
X28 = (1 << 28) - 1  # 28 bits: 268435455
X33 = (1 << 33) - 1  # 33 bits: 8589934591
X40 = (1 << 40) - 1  # 40 bits: 1099511627775
X60 = (1 << 60) - 1  # 60 bits: 1152921504606846975

# Bit positions for unpacking dex_variables
BITS_DEX_LITE_DEX_VARIABLES_FEE = 0
BITS_DEX_LITE_DEX_VARIABLES_REVENUE_CUT = 13
BITS_DEX_LITE_DEX_VARIABLES_REBALANCING_STATUS = 20
BITS_DEX_LITE_DEX_VARIABLES_CENTER_PRICE_SHIFT_ACTIVE = 22
BITS_DEX_LITE_DEX_VARIABLES_CENTER_PRICE = 23
BITS_DEX_LITE_DEX_VARIABLES_CENTER_PRICE_CONTRACT_ADDRESS = 63
BITS_DEX_LITE_DEX_VARIABLES_RANGE_PERCENT_SHIFT_ACTIVE = 82
BITS_DEX_LITE_DEX_VARIABLES_UPPER_PERCENT = 83
BITS_DEX_LITE_DEX_VARIABLES_LOWER_PERCENT = 97
BITS_DEX_LITE_DEX_VARIABLES_THRESHOLD_PERCENT_SHIFT_ACTIVE = 111
BITS_DEX_LITE_DEX_VARIABLES_UPPER_SHIFT_THRESHOLD_PERCENT = 112
BITS_DEX_LITE_DEX_VARIABLES_LOWER_SHIFT_THRESHOLD_PERCENT = 119
BITS_DEX_LITE_DEX_VARIABLES_TOKEN_0_DECIMALS = 126
BITS_DEX_LITE_DEX_VARIABLES_TOKEN_1_DECIMALS = 131
BITS_DEX_LITE_DEX_VARIABLES_TOKEN_0_TOTAL_SUPPLY_ADJUSTED = 136
BITS_DEX_LITE_DEX_VARIABLES_TOKEN_1_TOTAL_SUPPLY_ADJUSTED = 196

# RangeShift bit positions
BITS_DEX_LITE_RANGE_SHIFT_OLD_UPPER_RANGE_PERCENT = 0
BITS_DEX_LITE_RANGE_SHIFT_OLD_LOWER_RANGE_PERCENT = 14
BITS_DEX_LITE_RANGE_SHIFT_TIME_TO_SHIFT = 28
BITS_DEX_LITE_RANGE_SHIFT_TIMESTAMP = 48

# CenterPriceShift bit positions  
BITS_DEX_LITE_CENTER_PRICE_SHIFT_LAST_INTERACTION_TIMESTAMP = 0
BITS_DEX_LITE_CENTER_PRICE_SHIFT_SHIFTING_TIME = 33
BITS_DEX_LITE_CENTER_PRICE_SHIFT_MAX_CENTER_PRICE = 57
BITS_DEX_LITE_CENTER_PRICE_SHIFT_MIN_CENTER_PRICE = 85

# BigNumber expansion constants (for center price decompression)
DEFAULT_EXPONENT_SIZE = 8
DEFAULT_EXPONENT_MASK = (1 << DEFAULT_EXPONENT_SIZE) - 1


class FluidDexLiteLiquidityModule(LiquidityModule):
    """Fluid Dex Lite integration for GlueX simulation framework."""

    def get_amount_out(
        self, 
        pool_state: Dict, 
        fixed_parameters: Dict,
        input_token: Token, 
        output_token: Token,
        input_amount: int, 
    ) -> "tuple[int | None, int | None]":
        """Calculate output amount for given input. Returns (fee, amount_out) or (None, None) if invalid."""
        try:
            # Validate pool is initialized
            if pool_state['dex_variables'] == 0:
                raise Exception('DexNotInitialized')

            # Determine swap direction
            is_token0_to_token1 = input_token.address.lower() == fixed_parameters['token0_address'].lower()
            
            # Unpack state variables
            unpacked_vars = self._unpack_dex_variables(pool_state['dex_variables'])
            
            # Get current pricing with dynamic adjustments
            pricing_result = self._get_prices_and_reserves(pool_state, unpacked_vars)
            
            # Adjust input amount for token decimals
            if is_token0_to_token1:
                token_decimals = unpacked_vars['token0_decimals']
            else:
                token_decimals = unpacked_vars['token1_decimals']
                
            adjusted_amount_in = self._adjust_decimals_for_calculation(input_amount, token_decimals)
            
            if adjusted_amount_in < FOUR_DECIMALS or adjusted_amount_in > X60:
                raise Exception('InvalidSwapAmounts')
            if is_token0_to_token1:
                max_allowed = pricing_result['token0_imaginary_reserves'] // 2
            else:
                max_allowed = pricing_result['token1_imaginary_reserves'] // 2
                
            if adjusted_amount_in > max_allowed:
                raise Exception('ExcessiveSwapAmount')
            
            # Calculate fee
            fee_adjusted = SafeMath.div(SafeMath.mul(adjusted_amount_in, unpacked_vars['fee']), SIX_DECIMALS)
            amount_in_after_fee = SafeMath.sub(adjusted_amount_in, fee_adjusted)
            
            # Apply constant product formula
            if is_token0_to_token1:
                # token0 -> token1: amount_out = (amount_in * reserves1) / (reserves0 + amount_in)
                numerator = SafeMath.mul(amount_in_after_fee, pricing_result['token1_imaginary_reserves'])
                denominator = SafeMath.add(pricing_result['token0_imaginary_reserves'], amount_in_after_fee)
                amount_out = SafeMath.div(numerator, denominator)
                
                # Update token supplies with revenue cut
                revenue_cut_fee = SafeMath.div(
                    SafeMath.mul(fee_adjusted, unpacked_vars['revenue_cut']),
                    TWO_DECIMALS
                )
                net_amount_in = SafeMath.sub(adjusted_amount_in, revenue_cut_fee)
                updated_token0_supply = SafeMath.add(unpacked_vars['token0_total_supply_adjusted'], net_amount_in)
                
                # Check sufficient reserves
                if unpacked_vars['token1_total_supply_adjusted'] < amount_out:
                    raise Exception('TokenReservesTooLow')
                    

                updated_token1_supply = SafeMath.sub(unpacked_vars['token1_total_supply_adjusted'], amount_out)
                
                # Check token reserves ratio
                min_token1_required = SafeMath.div(
                    SafeMath.mul(updated_token0_supply, pricing_result['center_price']),
                    SafeMath.mul(PRICE_PRECISION, MINIMUM_LIQUIDITY_SWAP)
                )
                if updated_token1_supply < min_token1_required:
                    raise Exception('TokenReservesRatioTooHigh')
                    
                # Adjust output for token1 decimals
                final_amount_out = self._adjust_decimals_for_output(amount_out, unpacked_vars['token1_decimals'])
                
            else:
                # token1 -> token0: amount_out = (amount_in * reserves0) / (reserves1 + amount_in)
                numerator = SafeMath.mul(amount_in_after_fee, pricing_result['token0_imaginary_reserves'])
                denominator = SafeMath.add(pricing_result['token1_imaginary_reserves'], amount_in_after_fee)
                amount_out = SafeMath.div(numerator, denominator)
                
                # Update token supplies (Solidity line 71) - CRITICAL MISSING LOGIC
                # token1AdjustedSupply_ += amountIn_ - ((fee_ * revenueCut) / TWO_DECIMALS);
                revenue_cut_fee = SafeMath.div(
                    SafeMath.mul(fee_adjusted, unpacked_vars['revenue_cut']),
                    TWO_DECIMALS
                )
                net_amount_in = SafeMath.sub(adjusted_amount_in, revenue_cut_fee)
                updated_token1_supply = SafeMath.add(unpacked_vars['token1_total_supply_adjusted'], net_amount_in)
                
                # Check sufficient reserves
                if unpacked_vars['token0_total_supply_adjusted'] < amount_out:
                    raise Exception('TokenReservesTooLow')
                    
                # Update token0 supply (Solidity line 76)
                updated_token0_supply = SafeMath.sub(unpacked_vars['token0_total_supply_adjusted'], amount_out)
                
                # Check token reserves ratio (Solidity line 78-80 - for token1->token0 swap)
                # if (token0AdjustedSupply < (token1AdjustedSupply * PRICE_PRECISION) / (centerPrice * MINIMUM_LIQUIDITY_SWAP))
                min_token0_required = SafeMath.div(
                    SafeMath.mul(updated_token1_supply, PRICE_PRECISION),
                    SafeMath.mul(pricing_result['center_price'], MINIMUM_LIQUIDITY_SWAP)
                )
                if updated_token0_supply < min_token0_required:
                    raise Exception('TokenReservesRatioTooHigh')
                    
                # Adjust output for token0 decimals
                final_amount_out = self._adjust_decimals_for_output(amount_out, unpacked_vars['token0_decimals'])
            
            # Convert fee back to original token units
            final_fee = self._adjust_decimals_for_output(fee_adjusted, token_decimals)
            
            return final_fee, final_amount_out
            
        except Exception as e:
            # Return None values for failed swaps
            return None, None

    def get_amount_in(
        self, 
        pool_state: Dict, 
        fixed_parameters: Dict,
        input_token: Token,
        output_token: Token,
        output_amount: int
    ) -> "tuple[int | None, int | None]":
        """
        Calculates the required input amount for a desired output amount.
        This uses inverse constant product formula calculations.
        
        :param pool_state: Current state of the Fluid Dex Lite pool
        :param fixed_parameters: Fixed parameters including token addresses
        :param input_token: Token being swapped in
        :param output_token: Token being swapped out
        :param output_amount: Desired amount of output token
        :return: (fee_amount, input_amount) tuple
        """
        try:
            # Validate pool is initialized
            if pool_state['dex_variables'] == 0:
                raise Exception('DexNotInitialized')

            # Determine swap direction
            is_token0_to_token1 = input_token.address.lower() == fixed_parameters['token0_address'].lower()
            
            # Unpack state variables
            unpacked_vars = self._unpack_dex_variables(pool_state['dex_variables'])
            
            # Get current pricing with dynamic adjustments
            pricing_result = self._get_prices_and_reserves(pool_state, unpacked_vars)
            
            # Adjust output amount for token decimals
            if is_token0_to_token1:
                output_token_decimals = unpacked_vars['token1_decimals']
                input_token_decimals = unpacked_vars['token0_decimals']
            else:
                output_token_decimals = unpacked_vars['token0_decimals']
                input_token_decimals = unpacked_vars['token1_decimals']
                
            adjusted_output_amount = self._adjust_decimals_for_calculation(output_amount, output_token_decimals)
            
            # Check sufficient reserves
            if is_token0_to_token1:
                if unpacked_vars['token1_total_supply_adjusted'] < adjusted_output_amount:
                    raise Exception('TokenReservesTooLow')
                    
                # Inverse constant product: amount_in = (amount_out * reserves0) / (reserves1 - amount_out)
                numerator = SafeMath.mul(adjusted_output_amount, pricing_result['token0_imaginary_reserves'])
                denominator = SafeMath.sub(pricing_result['token1_imaginary_reserves'], adjusted_output_amount)
                
                if denominator <= 0:
                    raise Exception('InvalidSwapAmounts')
                    
                amount_in_after_fee = SafeMath.div(numerator, denominator)
                
            else:
                if unpacked_vars['token0_total_supply_adjusted'] < adjusted_output_amount:
                    raise Exception('TokenReservesTooLow')
                    
                # Inverse constant product: amount_in = (amount_out * reserves1) / (reserves0 - amount_out)
                numerator = SafeMath.mul(adjusted_output_amount, pricing_result['token1_imaginary_reserves'])
                denominator = SafeMath.sub(pricing_result['token0_imaginary_reserves'], adjusted_output_amount)
                
                if denominator <= 0:
                    raise Exception('InvalidSwapAmounts')
                    
                amount_in_after_fee = SafeMath.div(numerator, denominator)
            
            # Calculate total amount including fee
            # amount_in_after_fee = amount_in * (1 - fee_rate)
            # amount_in = amount_in_after_fee / (1 - fee_rate)
            fee_rate = unpacked_vars['fee']
            fee_multiplier = SafeMath.sub(SIX_DECIMALS, fee_rate)
            amount_in_total_adjusted = SafeMath.div(SafeMath.mul(amount_in_after_fee, SIX_DECIMALS), fee_multiplier)
            fee_amount_adjusted = SafeMath.sub(amount_in_total_adjusted, amount_in_after_fee)
            
            # Validate amount bounds
            if amount_in_total_adjusted < FOUR_DECIMALS or amount_in_total_adjusted > X60:
                raise Exception('InvalidSwapAmounts')
            
            # Check against half of reserves
            if is_token0_to_token1:
                max_allowed = pricing_result['token0_imaginary_reserves'] // 2
            else:
                max_allowed = pricing_result['token1_imaginary_reserves'] // 2
                
            if amount_in_total_adjusted > max_allowed:
                raise Exception('ExcessiveSwapAmount')
            
            # Adjust amounts back to original token decimals
            final_amount_in = self._adjust_decimals_for_output(amount_in_total_adjusted, input_token_decimals)
            final_fee = self._adjust_decimals_for_output(fee_amount_adjusted, input_token_decimals)
            
            return final_fee, final_amount_in
            
        except Exception as e:
            # Return None values for failed swaps
            return None, None

    def get_apy(self, pool_state: Dict) -> Decimal:
        """
        Returns APY for Fluid Dex Lite liquidity providers.
        Since we don't have access to external analytics APIs, we return a 
        reasonable estimate based on typical stablecoin pair performance.
        
        :param pool_state: Current state of the Fluid Dex Lite pool
        :return: APY as a decimal (e.g., 0.02 for 2%)
        """
        # For USDC-USDT pairs on Fluid Dex Lite, typical APY ranges from 1-3%
        # This is a conservative estimate based on:
        # - Fee collection from trading volume
        # - Stability of stablecoin pairs
        # - Historical performance of similar pools
        return Decimal('0.02')  # 2% APY - reasonable for stablecoin pairs

    def get_tvl(self, pool_state: Dict, token: Optional[Token] = None) -> Decimal:
        """
        Calculates the total value locked in the Fluid Dex Lite pool.
        For USDC-USDT pairs, both tokens are ~$1 stablecoins, so we can 
        directly sum the token amounts (following Valantis pattern).
        
        :param pool_state: Current state of the Fluid Dex Lite pool
        :param token: Optional specific token to get TVL for
        :return: TVL in USD terms (since USDC/USDT are ~$1 each)
        """
        try:
            unpacked_vars = self._unpack_dex_variables(pool_state['dex_variables'])
            
            # Get token supplies (these are in adjusted 9-decimal precision)
            token0_supply = unpacked_vars['token0_total_supply_adjusted']
            token1_supply = unpacked_vars['token1_total_supply_adjusted']
            
            # Convert to actual token amounts (6 decimals for USDC/USDT)
            token0_decimals = unpacked_vars['token0_decimals']
            token1_decimals = unpacked_vars['token1_decimals']
            
            actual_token0_amount = self._adjust_decimals_for_output(token0_supply, token0_decimals)
            actual_token1_amount = self._adjust_decimals_for_output(token1_supply, token1_decimals)
            
            # Convert to decimal values (divide by token decimals to get actual units)
            token0_value = Decimal(actual_token0_amount) / Decimal(10 ** token0_decimals)
            token1_value = Decimal(actual_token1_amount) / Decimal(10 ** token1_decimals)
            
            if token is not None:
                # Return TVL for specific token
                # For USDC-USDT, both are ~$1, so token value = USD value
                if hasattr(token, 'symbol'):
                    if token.symbol == 'USDC':
                        return token0_value
                    elif token.symbol == 'USDT':
                        return token1_value
                return Decimal('0')
            else:
                # Return total TVL: for USDC-USDT, both are ~$1 stablecoins
                # So total TVL = token0_amount + token1_amount (in USD)
                return token0_value + token1_value
                
        except Exception as e:
            # Return 0 for errors
            return Decimal('0')

    def _unpack_dex_variables(self, dex_variables: int) -> Dict:
        """
        Unpacks the packed dex_variables uint256 into individual components.
        This mirrors the bit manipulation from the Solidity contract.
        """
        return {
            'fee': (dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_FEE) & X13,
            'revenue_cut': (dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_REVENUE_CUT) & X7,
            'rebalancing_status': (dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_REBALANCING_STATUS) & X2,
            'center_price_shift_active': ((dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_CENTER_PRICE_SHIFT_ACTIVE) & X1) == 1,
            'center_price': (dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_CENTER_PRICE) & X40,
            'center_price_contract_address': (dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_CENTER_PRICE_CONTRACT_ADDRESS) & X19,
            'range_percent_shift_active': ((dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_RANGE_PERCENT_SHIFT_ACTIVE) & X1) == 1,
            'upper_percent': (dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_UPPER_PERCENT) & X14,
            'lower_percent': (dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_LOWER_PERCENT) & X14,
            'threshold_percent_shift_active': ((dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_THRESHOLD_PERCENT_SHIFT_ACTIVE) & X1) == 1,
            'upper_shift_threshold_percent': (dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_UPPER_SHIFT_THRESHOLD_PERCENT) & X7,
            'lower_shift_threshold_percent': (dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_LOWER_SHIFT_THRESHOLD_PERCENT) & X7,
            'token0_decimals': (dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_TOKEN_0_DECIMALS) & X5,
            'token1_decimals': (dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_TOKEN_1_DECIMALS) & X5,
            'token0_total_supply_adjusted': (dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_TOKEN_0_TOTAL_SUPPLY_ADJUSTED) & X60,
            'token1_total_supply_adjusted': (dex_variables >> BITS_DEX_LITE_DEX_VARIABLES_TOKEN_1_TOTAL_SUPPLY_ADJUSTED) & X60,
        }

    def _get_prices_and_reserves(self, pool_state: Dict, unpacked_vars: Dict) -> Dict:
        """Calculate current prices and imaginary reserves."""
        # Get current timestamp for calculations (matches block.timestamp in Solidity)
        current_timestamp = int(time.time())  # Unix timestamp in seconds
        
        # Start with center price from dex_variables
        center_price = unpacked_vars['center_price']
        
        # Expand center price (equivalent to _expandCenterPrice)
        center_price_expanded = self._expand_center_price(center_price)
        
        # Apply center price shifting if active
        if unpacked_vars['center_price_shift_active']:
            center_price_shift_data = pool_state['center_price_shift']
            center_price_expanded = self._apply_center_price_shifting(
                center_price_expanded, center_price_shift_data, current_timestamp
            )
        
        # Get range percentages with shifting
        upper_range_percent = unpacked_vars['upper_percent']
        lower_range_percent = unpacked_vars['lower_percent']
        
        if unpacked_vars['range_percent_shift_active']:
            range_shift_data = pool_state['range_shift']
            upper_range_percent, lower_range_percent = self._apply_range_shifting(
                upper_range_percent, lower_range_percent, range_shift_data, current_timestamp
            )
        
        # Calculate range prices - CORRECTED to match Solidity contract
        # upper_range_price = (center_price * FOUR_DECIMALS) / (FOUR_DECIMALS - upper_range_percent)
        # lower_range_price = (center_price * (FOUR_DECIMALS - lower_range_percent)) / FOUR_DECIMALS
        upper_range_price = SafeMath.div(
            SafeMath.mul(center_price_expanded, FOUR_DECIMALS),
            SafeMath.sub(FOUR_DECIMALS, upper_range_percent)
        )
        lower_range_price = SafeMath.div(
            SafeMath.mul(center_price_expanded, SafeMath.sub(FOUR_DECIMALS, lower_range_percent)),
            FOUR_DECIMALS
        )
        
        # Rebalancing logic from contract lines 311-364
        temp_ = unpacked_vars['rebalancing_status']
        temp2_ = 0
        if temp_ > 1:
            center_price_shift_data = pool_state.get('center_price_shift', 0)
            if temp_ == 2:
                # Price shifting towards upper range
                temp2_ = center_price_shift_data
                shifting_time = (temp2_ >> BITS_DEX_LITE_CENTER_PRICE_SHIFT_SHIFTING_TIME) & X24
                time_elapsed = current_timestamp - ((temp2_ >> BITS_DEX_LITE_CENTER_PRICE_SHIFT_LAST_INTERACTION_TIMESTAMP) & X33)
                
                if time_elapsed < shifting_time:
                    center_price_expanded = center_price_expanded + SafeMath.div(
                        SafeMath.mul(SafeMath.sub(upper_range_price, center_price_expanded), time_elapsed),
                        shifting_time
                    )
                else:
                    # 100% price shifted
                    center_price_expanded = upper_range_price
                    
            elif temp_ == 3:
                # Price shifting towards lower range
                temp2_ = center_price_shift_data
                shifting_time = (temp2_ >> BITS_DEX_LITE_CENTER_PRICE_SHIFT_SHIFTING_TIME) & X24
                time_elapsed = current_timestamp - ((temp2_ >> BITS_DEX_LITE_CENTER_PRICE_SHIFT_LAST_INTERACTION_TIMESTAMP) & X33)
                
                if time_elapsed < shifting_time:
                    center_price_expanded = center_price_expanded - SafeMath.div(
                        SafeMath.mul(SafeMath.sub(center_price_expanded, lower_range_price), time_elapsed),
                        shifting_time
                    )
                else:
                    # 100% price shifted
                    center_price_expanded = lower_range_price
            
            # Apply min/max bounds if rebalancing occurred
            if temp2_ > 0:
                # Make sure center price is within min and max bounds
                # temp_ => max center price
                temp_ = (temp2_ >> BITS_DEX_LITE_CENTER_PRICE_SHIFT_MAX_CENTER_PRICE) & X28
                temp_ = (temp_ >> DEFAULT_EXPONENT_SIZE) << (temp_ & DEFAULT_EXPONENT_MASK)
                if center_price_expanded > temp_:
                    # if center price is greater than max center price
                    center_price_expanded = temp_
                else:
                    # check if center price is less than min center price
                    # temp_ => min center price  
                    temp_ = (temp2_ >> BITS_DEX_LITE_CENTER_PRICE_SHIFT_MIN_CENTER_PRICE) & X28
                    temp_ = (temp_ >> DEFAULT_EXPONENT_SIZE) << (temp_ & DEFAULT_EXPONENT_MASK)
                    if center_price_expanded < temp_:
                        center_price_expanded = temp_
                
                # Update range prices
                upper_range_price = SafeMath.div(
                    SafeMath.mul(center_price_expanded, FOUR_DECIMALS),
                    SafeMath.sub(FOUR_DECIMALS, upper_range_percent)
                )
                lower_range_price = SafeMath.div(
                    SafeMath.mul(center_price_expanded, SafeMath.sub(FOUR_DECIMALS, lower_range_percent)),
                    FOUR_DECIMALS
                )
        
        # Calculate geometric mean for reserves calculation
        geometric_mean = self._sqrt(SafeMath.mul(upper_range_price, lower_range_price))
        
        # Determine calculation method based on geometric mean vs price precision
        if geometric_mean < PRICE_PRECISION:
            # Normal calculation - pass real token supplies as rx and ry
            token0_imaginary_reserves, token1_imaginary_reserves = self._calculate_reserves_normal(
                upper_range_price, lower_range_price, geometric_mean,
                unpacked_vars['token0_total_supply_adjusted'], 
                unpacked_vars['token1_total_supply_adjusted']
            )
        else:
            # Inverse calculation (swapped order as per contract)
            token1_imaginary_reserves, token0_imaginary_reserves = self._calculate_reserves_normal(
                SafeMath.div(SafeMath.mul(PRICE_PRECISION, PRICE_PRECISION), lower_range_price),
                SafeMath.div(SafeMath.mul(PRICE_PRECISION, PRICE_PRECISION), upper_range_price),
                SafeMath.div(SafeMath.mul(PRICE_PRECISION, PRICE_PRECISION), geometric_mean),
                unpacked_vars['token1_total_supply_adjusted'],
                unpacked_vars['token0_total_supply_adjusted']
            )
        
        # Add real supplies to imaginary reserves
        token0_imaginary_reserves = SafeMath.add(token0_imaginary_reserves, unpacked_vars['token0_total_supply_adjusted'])
        token1_imaginary_reserves = SafeMath.add(token1_imaginary_reserves, unpacked_vars['token1_total_supply_adjusted'])
        
        return {
            'center_price': center_price_expanded,
            'upper_range_price': upper_range_price,
            'lower_range_price': lower_range_price,
            'token0_imaginary_reserves': token0_imaginary_reserves,
            'token1_imaginary_reserves': token1_imaginary_reserves,
        }

    def _expand_center_price(self, compressed_price: int) -> int:
        """
        Expands a compressed center price to full precision.
        Implements the exact BigNumber expansion from the contract:
        centerPrice_ = (centerPrice_ >> DEFAULT_EXPONENT_SIZE) << (centerPrice_ & DEFAULT_EXPONENT_MASK)
        """
        if compressed_price == 0:
            return PRICE_PRECISION
        
        # BigNumber format: upper bits = coefficient, lower 8 bits = exponent
        
        coefficient = compressed_price >> DEFAULT_EXPONENT_SIZE
        exponent = compressed_price & DEFAULT_EXPONENT_MASK
        
        # Expand: coefficient * 2^exponent
        expanded_price = coefficient << exponent
        
        return expanded_price

    def _apply_center_price_shifting(self, center_price: int, center_price_shift_data: int, current_timestamp: int) -> int:
        """
        Applies center price shifting based on time and shift parameters.
        """
        # Extract shift parameters
        shifting_time = (center_price_shift_data >> BITS_DEX_LITE_CENTER_PRICE_SHIFT_SHIFTING_TIME) & X24
        last_interaction_timestamp = center_price_shift_data & X33
        
        if shifting_time == 0 or current_timestamp <= last_interaction_timestamp:
            return center_price
        
        time_elapsed = min(current_timestamp - last_interaction_timestamp, shifting_time)
        
        # Get min and max prices
        max_center_price = (center_price_shift_data >> BITS_DEX_LITE_CENTER_PRICE_SHIFT_MAX_CENTER_PRICE) & X28
        min_center_price = (center_price_shift_data >> BITS_DEX_LITE_CENTER_PRICE_SHIFT_MIN_CENTER_PRICE) & X28
        
        # Expand prices
        max_price_expanded = self._expand_center_price(max_center_price)
        min_price_expanded = self._expand_center_price(min_center_price)
        
        # Calculate shifted price
        if center_price > max_price_expanded:
            # Shift down towards max
            price_diff = center_price - max_price_expanded
            shift_amount = SafeMath.div(SafeMath.mul(price_diff, time_elapsed), shifting_time)
            return center_price - shift_amount
        elif center_price < min_price_expanded:
            # Shift up towards min
            price_diff = min_price_expanded - center_price
            shift_amount = SafeMath.div(SafeMath.mul(price_diff, time_elapsed), shifting_time)
            return center_price + shift_amount
        else:
            return center_price

    def _apply_range_shifting(self, upper_range: int, lower_range: int, range_shift_data: int, current_timestamp: int) -> Tuple[int, int]:
        """
        Applies range shifting based on time and shift parameters.
        """
        shift_duration = (range_shift_data >> BITS_DEX_LITE_RANGE_SHIFT_TIME_TO_SHIFT) & X20
        start_timestamp = (range_shift_data >> BITS_DEX_LITE_RANGE_SHIFT_TIMESTAMP) & X33
        
        if start_timestamp + shift_duration < current_timestamp:
            # Shifting fully done
            return upper_range, lower_range
        
        time_passed = current_timestamp - start_timestamp
        old_upper_range = (range_shift_data >> BITS_DEX_LITE_RANGE_SHIFT_OLD_UPPER_RANGE_PERCENT) & X14
        old_lower_range = (range_shift_data >> BITS_DEX_LITE_RANGE_SHIFT_OLD_LOWER_RANGE_PERCENT) & X14
        
        # Calculate new ranges
        new_upper = self._calc_shifting_done(upper_range, old_upper_range, time_passed, shift_duration)
        new_lower = self._calc_shifting_done(lower_range, old_lower_range, time_passed, shift_duration)
        
        return new_upper, new_lower



    def _calc_shifting_done(self, target_value: int, old_value: int, time_passed: int, total_time: int) -> int:
        """
        Calculates the current value during a linear shift between old and target values.
        """
        if total_time == 0:
            return target_value
        
        if target_value > old_value:
            diff = target_value - old_value
            progress = SafeMath.div(SafeMath.mul(diff, time_passed), total_time)
            return old_value + progress
        else:
            diff = old_value - target_value
            progress = SafeMath.div(SafeMath.mul(diff, time_passed), total_time)
            return old_value - progress

    def _calculate_reserves_normal(self, upper_price: int, lower_price: int, geometric_mean: int, rx: int, ry: int) -> Tuple[int, int]:
        """
        Calculates imaginary reserves using _calculateReservesOutsideRange from the contract.
        
        This implements the exact mathematical formula from helpers.sol lines 107-118:
        xa = p2 + sqrt((rx * ry * PRICE_PRECISION / p1) + (p2 * p2))
        yb = xa * gp / PRICE_PRECISION
        
        Args:
            upper_price: Pa in the contract (upper range price or 1/lower range price for inverse)
            lower_price: Pb in the contract (not used directly in formula)
            geometric_mean: GP in the contract (geometric mean of prices)
            rx: Real reserves of token X (token0 or token1 supply)
            ry: Real reserves of token Y (token1 or token0 supply)
        """
        
        # Implement the exact Solidity formula:
        # p1 = upper_price - geometric_mean
        p1 = SafeMath.sub(upper_price, geometric_mean)
        
        # p2 = (gp * rx + ry * PRICE_PRECISION) / (2 * p1)
        numerator = SafeMath.add(
            SafeMath.mul(geometric_mean, rx),
            SafeMath.mul(ry, PRICE_PRECISION)
        )
        denominator = SafeMath.mul(2, p1)
        p2 = SafeMath.div(numerator, denominator)
        
        # Calculate part3 = (rx * ry * PRICE_PRECISION) / p1
        part3 = SafeMath.div(
            SafeMath.mul(SafeMath.mul(rx, ry), PRICE_PRECISION),
            p1
        )
        
        # xa = p2 + sqrt(part3 + p2^2)
        sqrt_arg = SafeMath.add(part3, SafeMath.mul(p2, p2))
        xa = SafeMath.add(p2, self._sqrt(sqrt_arg))
        
        # yb = xa * gp / PRICE_PRECISION
        yb = SafeMath.div(SafeMath.mul(xa, geometric_mean), PRICE_PRECISION)
        
        return xa, yb

    def _sqrt(self, x: int) -> int:
        """
        Integer square root using Newton's method.
        """
        if x == 0:
            return 0
        
        # Initial guess
        z = x
        y = SafeMath.div(SafeMath.add(x, 1), 2)
        
        while y < z:
            z = y
            y = SafeMath.div(SafeMath.add(SafeMath.div(x, y), y), 2)
        
        return z

    def _adjust_decimals_for_calculation(self, amount: int, token_decimals: int) -> int:
        """
        Adjusts token amount to 9-decimal precision for internal calculations.
        """
        if token_decimals > TOKENS_DECIMALS_PRECISION:
            power = token_decimals - TOKENS_DECIMALS_PRECISION
            return SafeMath.div(amount, 10 ** power)
        else:
            power = TOKENS_DECIMALS_PRECISION - token_decimals
            return SafeMath.mul(amount, 10 ** power)

    def _adjust_decimals_for_output(self, amount: int, token_decimals: int) -> int:
        """
        Adjusts amount from 9-decimal precision back to token's native decimals.
        """
        if token_decimals > TOKENS_DECIMALS_PRECISION:
            power = token_decimals - TOKENS_DECIMALS_PRECISION
            return SafeMath.mul(amount, 10 ** power)
        else:
            power = TOKENS_DECIMALS_PRECISION - token_decimals
            return SafeMath.div(amount, 10 ** power)