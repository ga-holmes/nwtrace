from __future__ import annotations
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import rasterio as rio

# Adaptive Stormwater Infrastructure (ASI) Algorithm, adapted from Choi et al. (2011) : 10.1016/j.cageo.2010.07.008
import time

import tempfile
import numpy as np
from pathlib import Path
import geopandas as gpd
from whitebox import WhiteboxTools
from .raster_utils import sample_raster_points
from ._rasterio import get_rasterio
import os
import warnings

# Defining globals here (will likely be an object later)

class ASI:

    def __init__(
        self,
        d8_flow_direction_raster: str | Path | np.ndarray | rio.io.DatasetReader,
        inlet_connections: dict,
        outfall_locations: dict,
        inlet_locations: dict,
        watershed_type: str = "OUTFALL",
        d8_map: dict = None,
        nodata: int = -32768,
        raster_type: type = np.int32,
        inlet_radius: int = 0

    ) -> None:
        """
        Initializes a new ASI instance that can be used to perform flow accumulation via the 'Adaptive Stormwater Infrastructure' algorithm presented in Choi et al. (2011)

        Parameters
        ----------
        d8_flow_direction_raster : str | Path | np.ndarray | rio.io.DatasetReader
            A raster that is encoded with d8 flow direction values corresponding to 'direction_map' (whiteboxtools mapping by default, defined in function). May be a filepath.
        inlet_connections : dict
            A dictionary of the form { OF_ID: [INLET_ID, ...] } representing which inlets each outfall is connected to
        outfall_locations : dict
            A dictionary of the form { (row, column): OF_ID } representing the location of each outfall in the provided d8_flow_direction raster
        inlet_locations : dict
            A dictionary of the form { INLET_ID: (row, column) } representing the location of each inlet in the provided d8_flow_direction raster
        watershed_type : str, optional
            Defines how to assign watershed classes. 
            Options: 
                - OUTFALL (Give each outfall a catchment), 
                - OUTLET (catchments for seed cells/edges only), 
                - INLET (Give each Inlet a catchment). 
            by default "OUTFALL"
        d8_map : dict, optional
            A dictionary that maps the values in the d8 flow direction raster to 'directions'. 
            If none, whiteboxtools directions will be used (defined in function).
            Must be ff the form:
                {
                    "Sink":   0,   # Sink
                    "NE":     1,  # NE
                    "E":      2,   # E
                    "SE":     4,    # SE
                    "S":      8,     # S
                    "SW":     16,    # SW
                    "W" :     32,     # W
                    "NW":     64,    # NW
                    "N" :     128      # N
                }
            , by default None
        nodata: int, optional
            The NoData integer set for the supplied d8_direction raster, by default -32768
        raster_type : type, optional
            The datatype to use for the watershed & accumulation rasters, by default np.int32
        inlet_radius : int, optional
            The number of cells out from each inlet to direct flow from. At 0, inlets are set to sinks. Maximum 2. By default, 0

        Raises
        ------
        ValueError
            If the d8_flow_direction_raster is not a correct type and cannot be converted to a numpy array.
        """

        rio = get_rasterio()

        # load d8 file using rasterio or assign
        
        if isinstance(d8_flow_direction_raster, (str, Path)):
            with rio.open(d8_flow_direction_raster) as src:
                self.d8_dir = src.read(1).astype(np.int32)
                self.crs = src.crs
                self.transform = src.transform
        elif isinstance(d8_flow_direction_raster, np.ndarray):
            self.d8_dir = d8_flow_direction_raster.astype(np.int32)
            
            # TODO: Implement handling for crs & transform in this case
            
        elif isinstance(d8_flow_direction_raster, (rio.io.DatasetReader)):
            src = d8_flow_direction_raster
            self.d8_dir = src.read(1).astype(np.int32)
            self.crs = src.crs
            self.transform = src.transform
        else:
            raise ValueError(
                "'d8_flow_direction_raster' must be a valid file path or a numpy array or a rasterio DatasetReader."
            )

        if not np.issubdtype(raster_type, np.number):
            raise ValueError(
                "'raster_type' must be a numeric data type."
            )
    
        self.raster_type = raster_type
        
        # set the nodata value
        self.nodata = nodata

        # TODO: May update this to a better system that gets all this info from a single array or table such as in the Choi paper
        self.inlet_connections = inlet_connections
        self.outfall_locations = outfall_locations
        self.inlet_locations = inlet_locations

        self.watershed_type = watershed_type
        
        # TODO: add checks to make sure the form submitted by d8_map is valid
        if d8_map == None:
            # d8 direction to vector map for whitebox tools encoding
            self.d8_map = {
                "SINK":   0,   # Sink
                "NE":     1,  # NE
                "E":      2,   # E
                "SE":     4,    # SE
                "S":      8,     # S
                "SW":     16,    # SW
                "W" :     32,     # W
                "NW":     64,    # NW
                "N" :     128      # N
            }
                        
        # d8 direction to vector map for whitebox tools encoding
        self.direction_map = {
            self.d8_map["SINK"]: (0,0),   # Sink
            self.d8_map["NE"]:   (-1,1),  # NE
            self.d8_map["E"]:    (0,1),   # E
            self.d8_map["SE"]:   (1,1),    # SE
            self.d8_map["S"]:    (1,0),     # S
            self.d8_map["SW"]:   (1,-1),    # SW
            self.d8_map["W"]:    (0,-1),     # W
            self.d8_map["NW"]:   (-1,-1),    # NW
            self.d8_map["N"]:    (-1,0)      # N
        }

        self.max_rows = np.shape(self.d8_dir)[0]
        self.max_cols = np.shape(self.d8_dir)[1]
        
        # initialize empty arrays for watershed and accumulation
        self._init_accumulation_rasters()

        # create the inlet & outfall mask that indicates the locations of outfalls in the dataset
        self.outfall_mask = np.zeros_like(self.d8_dir)
        self.inlet_mask = np.zeros_like(self.d8_dir)

        for r,c in outfall_locations.keys():
            self.outfall_mask[r,c] = 1
            
        for r,c in inlet_locations.values():
            self.inlet_mask[r,c] = 1
            
        # sets inlets to sinks in the pointer raster and directs flow to them depending on R
        self._install_inlets(R=inlet_radius)
    
    def _init_accumulation_rasters(self):
        """
        modular raster initialization so it can be repeated when the accumulation is re-calculated
        """
        # initialize empty arrays for watershed and accumulation
        self.d8_accum = np.zeros_like(self.d8_dir, dtype=self.raster_type)
        self.d8_watershed = np.full_like(self.d8_dir, fill_value=self.nodata, dtype=self.raster_type) # array of ints assigned sequentially, then realted to an ID table
        self.watershed_table = dict()
        
        # visited cells during process
        nrows, ncols = self.d8_dir.shape
        self.visited_cells = np.zeros((nrows,ncols), dtype=bool)

    def _install_inlets(self, R: int):
        """
        At each inlet location on the d8 pointer, set d8_dir to sink and direct flow towards the inlet according to the convolution radius

        Parameters
        ----------
        R : int
            The number of cells away from each inlet to pull from. R==0 only sets inlets to sinks, R > 0 will direct flow on all sides into the inlet. R > 2 is not implemented, and would entail more complex calculations.

        """
        if R < 0:
            raise ValueError("R must be >= 0")
        elif R > 2:
            raise NotImplementedError(f"Warning/Error: R=={R} > 2. Convolutions greater than 2 introduce complexity and performance issues. If you really need > 2 (ex. very high resolution data), the angle between cells and inlets will need to be calculated.")
        
        # set inlets to sinks
        inlet_mask = self.inlet_mask > 0
        self.d8_dir[inlet_mask] = self.d8_map["SINK"]
        
        if R == 0:
            return
        
        rows, cols = self.d8_dir.shape
        best = np.where(inlet_mask, 0.0, np.inf)
        
        # reverses self.direction_map
        step_to_code = {step: code for code, step in self.direction_map.items()}
        for r0,c0 in self.inlet_locations.values():
            
            for dr in range(-R, R + 1):
                for dc in range(-R, R + 1):
                    
                    # skip the inlet cell
                    if dr == 0 and dc == 0:
                        continue
                    
                    r = r0 + dr
                    c = c0 + dc
                    
                    # if out of bounds, skip
                    if not (0 <= r < rows and 0 <= c < cols):
                        continue
                    
                    # don't overwrite any cells that are inlets, outfalls, or nodata
                    if inlet_mask[r,c] or self.outfall_mask[r,c] > 0 or self.d8_dir[r,c] == self.nodata:
                        continue
                    
                    # get the distance between the inlet and the neighbour. The shortest distance will always be chosen
                    # (this handles cases where inlets are close to eachother, picks the closest inlet)
                    dist = np.hypot(dr, dc)
                    if dist >= best[r,c]:
                        continue
                    
                    # finds the direction towards the inlet from the row and column offset
                    # ex. whem dr = -1 and dc = -2, the cell is neighbour (-1, -2). The statement then yields step = (1 - 0, 1 - 0) = (1, 1) = NE direction
                    step = ((dr < 0) - (dr > 0), (dc < 0) - (dc > 0))
                    
                    self.d8_dir[r,c] = step_to_code[step]
                    best[r, c] = dist
        
    
    # Returns cell coordinates for cells that drain into (x, y) of the D8 flow direction raster
    def _get_d8_neighbours(self, r: int, c: int) -> list:
        """
        Given an input cell in self.d8_dir, finds all surrounding cells that flow into [r, c]

        Parameters
        ----------
        r : int
            The row of the target cell in self.d8_dir
        c : int
            The column of the target cell in self.d8_dir

        Returns
        -------
        list
            A list of cells that flow into self.d8_dir[r, c]
        """

        # List of tuples
        neighbours = []

        # this is a static list, i.e. always the same
        all_neighbours = [
            (-1,-1), (-1,0), (-1,1),
            (0,-1),          (0,1),
            (1,-1),  (1,0),  (1,1)
        ]

        # for all cells
        for dr, dc in all_neighbours:

            nr = r + dr
            nc = c + dc

            # Skip cells outside raster extent
            if nr < 0 or nr >= self.max_rows or nc < 0 or nc >= self.max_cols:
                continue

            n = self.d8_dir[nr, nc]
            
            # handle noData values
            if n == self.nodata:
                continue

            # get the vector value for the d8 number at n
            dn = self.direction_map[n]

            # check for inflow to (x,y)
            if dn == ((-1 * dr), (-1 * dc)):
                
                o_id = None
                # check if it's an outfall, if yes, assign outfall ID
                if self.outfall_mask[nr, nc] == 1:
                    o_id = self.outfall_locations[(nr, nc)]
                    
                # check if it's an inlet, if yes, indicate true
                is_inlet = (self.inlet_mask[nr, nc] == 1)

                neighbours.append((nr, nc, o_id, is_inlet))

        return neighbours

    def get_seed_cells(self, d8_dir, exclude_mask = None) -> list:
        """
        Compares all sinks in d8_dir to inlet locations (or the contents of to_exclude) 
        and excludes inlets from seed cells.

        Parameters
        ----------
        d8_dir : _type_
            _description_
        exclude_mask : a , optional
            _description_, by default None

        Returns
        -------
        list
            A list of seed cells that can be iterated through and used for interative_asi() to calculate flow accumulation and watersheds.
        """
        
        if exclude_mask is not None:
            sink_mask = (d8_dir == 0) & (~exclude_mask)
        else: 
            sink_mask = (d8_dir == 0)

        sink_cells = [tuple(rc) for rc in np.argwhere(sink_mask)]

        return sink_mask, sink_cells


    # NOTE: The recursive function does not stop accumulation beyond inlets, thus flow is duplicated. It may also allow double counting in other cases depending on topology.
    def recursive_asi(self, r: int, c: int, id: str, o_id: str = None):
        """
        Recursively trace from accumulation from the given seed cell, 
        referencing Outfall-Inlet connections and filling in self.watershed 
        to indicate catchments based on self.watershed_type. 
        
        May run into RecursionError for moderate-large datasets. iterative_asi() is preferred for all use cases.

        Parameters
        ----------
        r : int
            Location of the row of the cell to start at.
        c : int
            Location of the row of the cell to start at.
        id : str
            The ID of the seed cell, will be propagated depending on self.watershed_type (Default "OUTFALL")
        o_id : str, optional
            If withing the context of cells draining to an outfall, indicates the ID of the outall and propagates it. 
            Set within the function, by default None. ONLY USE IF THE SEED CELL IS AN OUTFALL (end of flow)
        """
        # r and c are the locations of 'seed' cells from which to initiate the recursive process
        # These are edge cells, or inlets with the 'undefined' indicator
        # Each seed cell will need to have a unique ID

        # ------------------------
        # The DEM will need to be modified to create intentional sinks at the locations of inlets
        # These sinks will then be given an indicator for use in the procedure

        # Add single flow to indicate it's been visited
        self.d8_accum[r, c] += 1
        
        # for every neighbour of (r,c)
        for (i,j, o_id, is_inlet) in self._get_d8_neighbours(r, c):
            # call this function on the current cell, id is propagated for assigning the watershed
            self.recursive_asi(i,j,id,o_id)

            # at the cell, set to the current value plus the accumulated flow to cell (i,j) - +1 for the flow to this cell
            self.d8_accum[r, c] = self.d8_accum[r, c] + self.d8_accum[i, j]
        
        # If cell (r,c) is an outfall:
        if o_id is not None:
            for i_id in self.inlet_connections[o_id]:

                p, q = self.inlet_locations[i_id]

                # placeholder for a potentially better system later
                match self.watershed_type:
                    case "OUTLET":
                        w_id = id
                    case "OUTFALL":
                        w_id = o_id
                    case "INLET":
                        w_id = i_id

                self.recursive_asi(p, q, w_id)

                self.d8_accum[r, c] = self.d8_accum[r, c] + self.d8_accum[p, q]
        
        # if this is the first time ID is added, create new entry in table
        if id not in self.watershed_table:
            v = len(self.watershed_table) + 1
            self.watershed_table[id] = v
        else:
            v = self.watershed_table[id]

        # assign watershed value
        self.d8_watershed[r, c] = v

    def iterative_asi(
        self, 
        r0: int, 
        c0: int, 
        id: str, 
        o_id: str = None, 
        re_acc = False
    ):
        """
        Iteratively trace from accumulation from the given seed cell, 
        referencing Outfall-Inlet connections and filling in self.watershed 
        to indicate catchments based on self.watershed_type

        Parameters
        ----------
        r0 : int
            Location of the row of the cell to start at.
        c0 : int
            Location of the row of the cell to start at.
        id : str
            The ID of the seed cell, will be propagated depending on self.watershed_type (Default "OUTFALL")
        o_id : str, optional
            If withing the context of cells draining to an outfall, indicates the ID of the outall and propagates it. 
            Set within the function, by default None. ONLY USE IF THE SEED CELL IS AN OUTFALL (end of flow)
        re_acc : bool, optional
            Set this to True to re-initialize the accumulation rasters and compute accumulation from scratch when this is called again.
            Otherwise, will ignore processing if the flow_acc & watershed rasters are not blank. By default, False
        """

        # This is called for each seed cell
        # r and c are the locations of 'seed' cells from which to initiate the recursive process
        # These are edge cells, or inlets with the 'undefined' indicator
        # Each seed cell will need to have a unique ID

        # ------------------------
        # The D8 raster will need to be modified to create intentional sinks at the locations of inlets
        # These sinks will then be given an indicator for use in the procedure

        # Instead of recursion, the operations are handled with a stack that acceprts arguments similarly to the function
        # Stack arguments: (row, column, watershed_id, outfall_id: may be none, ORDER (PRE=0, POST=1))
        # 'ORDER' is used to represent whether, for each cell visit, we should find children (i.e. get neighbours), or accumulate flow (flow cannot accumulate until we've reached the 'top' of the DEM)

        # if accumulation has already been computed:
        if self.d8_accum[r0, c0] != 0:
            # re-initialize the rasters if they've already been computed
            if re_acc:
                self._init_accumulation_rasters()
            
            else:
                print("accumulation already computed, canceling")
                return
        
        PRE = 0
        POST = 1
        
        stack = []
        # top of stack
        stack.append((r0, c0, id, o_id, PRE, None))
        
        while stack:
            r, c, id, o_id, phase, children = stack.pop()
            
            # pre visit
            if phase == PRE:
                
                # check if in visited
                if self.visited_cells[r, c]:
                    continue
                                
                self.visited_cells[r,c] = True
                
                children = self._get_d8_neighbours(r, c)
                    
                # push POST phase for next iteration
                stack.append((r, c, id, o_id, POST, children))
                
                # for every neighbour of (r,c)
                for (i,j, c_o_id, is_inlet) in children:    
                    # Append only if not visited
                    if not self.visited_cells[i,j]:
                        stack.append((i, j, id, c_o_id, PRE, None))

                # If cell (r,c) is an outfall:
                if o_id is not None:
                    for i_id in self.inlet_connections[o_id]:

                        p, q = self.inlet_locations[i_id]

                        w_id = {
                            "OUTLET": id,
                            "OUTFALL": o_id,
                            "INLET":  i_id
                        }[self.watershed_type]

                        # Push new inlet cell to stack including new watershed id (based on above)
                        if not self.visited_cells[p,q]:
                            stack.append((p, q, w_id, None, PRE, None))
                
            # post visit
            else:
                 
                # Add single flow to indicate it's been visited
                self.d8_accum[r, c] += 1
                
                # normal cell flow
                for ( i, j, _, is_inlet) in children:
                    # do not continue from this neighbour if it is an inlet
                    if self.visited_cells[i,j] and not is_inlet:
                        self.d8_accum[r, c] = self.d8_accum[r, c] + self.d8_accum[i, j]
                
                # outfall-inlet flow
                if o_id is not None:
                    for i_id in self.inlet_connections[o_id]:
                        p, q = self.inlet_locations[i_id]
                        
                        if self.visited_cells[p,q]:
                            self.d8_accum[r, c] = self.d8_accum[r, c] + self.d8_accum[p, q]
                                
                # if this is the first time ID is added, create new entry in table
                v = self.watershed_table.setdefault(id, len(self.watershed_table)+1)

                # assign watershed value
                self.d8_watershed[r, c] = v
                
                
    def iterative_asi_mass_flux(
        self, 
        loading: str | Path | np.ndarray, 
        efficiency: str | Path | np.ndarray, 
        absorption: str | Path | np.ndarray, 
        r0: int, 
        c0: int, 
        id: str, 
        o_id: str = None, 
        re_acc: bool = False
    ):
        """
        Iteratively trace from accumulation from the given seed cell, 
        referencing Outfall-Inlet connections and filling in self.watershed 
        to indicate catchments based on self.watershed_type

        Parameters
        ----------
        r0 : int
            Location of the row of the cell to start at.
        c0 : int
            Location of the row of the cell to start at.
        id : str
            The ID of the seed cell, will be propagated depending on self.watershed_type (Default "OUTFALL")
        o_id : str, optional
            If withing the context of cells draining to an outfall, indicates the ID of the outall and propagates it. 
            Set within the function, by default None. ONLY USE IF THE SEED CELL IS AN OUTFALL (end of flow)
        re_acc : bool, optional
            Set this to True to re-initialize the accumulation rasters and compute accumulation from scratch when this is called again.
            Otherwise, will ignore processing if the flow_acc & watershed rasters are not blank. By default, False
        """

        # This is called for each seed cell
        # r and c are the locations of 'seed' cells from which to initiate the recursive process
        # These are edge cells, or inlets with the 'undefined' indicator
        # Each seed cell will need to have a unique ID

        # ------------------------
        # The D8 raster will need to be modified to create intentional sinks at the locations of inlets
        # These sinks will then be given an indicator for use in the procedure

        # Instead of recursion, the operations are handled with a stack that acceprts arguments similarly to the function
        # Stack arguments: (row, column, watershed_id, outfall_id: may be none, ORDER (PRE=0, POST=1))
        # 'ORDER' is used to represent whether, for each cell visit, we should find children (i.e. get neighbours), or accumulate flow (flow cannot accumulate until we've reached the 'top' of the DEM)

        rio = get_rasterio()

        # if accumulation has already been computed:
        if self.d8_accum[r0, c0] != 0:
            # re-initialize the rasters if they've already been computed
            if re_acc:
                self._init_accumulation_rasters()
            
            else:
                print("accumulation already computed, canceling")
                return
        
        if isinstance(loading, (str, Path)):
            with rio.open(loading) as src:
                loading = src.read(1)

        if isinstance(efficiency, (str, Path)):
            with rio.open(efficiency) as src:
                efficiency = src.read(1)

        if isinstance(absorption, (str, Path)):
            with rio.open(absorption) as src:
                absorption = src.read(1)

        
        PRE = 0
        POST = 1
        
        stack = []
        # top of stack
        stack.append((r0, c0, id, o_id, PRE, None))
        
        while stack:
            r, c, id, o_id, phase, children = stack.pop()
            
            # pre visit
            if phase == PRE:
                
                # check if in visited
                if self.visited_cells[r, c]:
                    continue
                
                self.visited_cells[r,c] = True
                
                children = self._get_d8_neighbours(r, c)
                    
                # push POST phase for next iteration
                stack.append((r, c, id, o_id, POST, children))
                
                # for every neighbour of (r,c)
                for (i,j, c_o_id, is_inlet) in children:    
                    # Append only if not visited
                    if not self.visited_cells[i,j]:
                        stack.append((i, j, id, c_o_id, PRE, None))

                # If cell (r,c) is an outfall:
                if o_id is not None:
                    for i_id in self.inlet_connections[o_id]:

                        p, q = self.inlet_locations[i_id]

                        w_id = {
                            "OUTLET": id,
                            "OUTFALL": o_id,
                            "INLET":  i_id
                        }[self.watershed_type]

                        # Push new inlet cell to stack including new watershed id (based on above)
                        if not self.visited_cells[p,q]:
                            stack.append((p, q, w_id, None, PRE, None))
                
            # post visit
            else:
                
                self.d8_accum[r,c] += loading[r,c]
                
                # normal cell flow
                for ( i, j, _, is_inlet) in children:
                    # do not continue from this neighbour if it is an inlet
                    if self.visited_cells[i,j] and not is_inlet:
                        # accumulate here
                        self.d8_accum[r,c] += (self.d8_accum[i,j] - absorption[i,j]) * efficiency[i,j]
                
                # outfall-inlet flow
                if o_id is not None:
                    for i_id in self.inlet_connections[o_id]:
                        p, q = self.inlet_locations[i_id]
                        
                        if self.visited_cells[p,q]:
                            # accumulate here
                            self.d8_accum[r,c] += (self.d8_accum[p,q] - absorption[p,q]) * efficiency[p,q]
                                
                # if this is the first time ID is added, create new entry in table
                v = self.watershed_table.setdefault(id, len(self.watershed_table)+1)

                # assign watershed value
                self.d8_watershed[r, c] = v
    
    
# combined function for thalweg/single use

# combined function for thalweg/single use
def asi_flow_accumulation(
    dem: str | Path,
    output: str | Path,
    inlets: str | Path | gpd.GeoDataFrame,
    outfalls: str | Path | gpd.GeoDataFrame,
    inlet_id_field: str,
    outfall_id_field: str,
    connection_field: str,
    d8_file: str | Path = None
):
    """
    Given paths to a DEM and relevant rasters, generates a D8 flow direction raster.
    When inlet and outfalls locations are provided alongside connection information, 
    ASI is used to correctly route flow from inlets to outfalls.

    Parameters
    ----------
    dem : str | Path
        Path to a hydrologically corrected DEM.
    output : str | Path
        Path to output the accumulated raster to.
    inlets : str | Path | gpd.GeoDataFrame
        A point vector file or GeoDataFrame with the locations of inlets and their respective connections to an outfall.
    outfalls : str | Path | gpd.GeoDataFrame
        A point vector file or GeoDataFrame with the locations of outfalls.
    inlet_id_field : str
        The column name representing the ID of inlets.
    outfall_id_field : str
        The column name representing the ID of outfalls.
    connection_field : str
        The column name in the inlet data relating each inlet to an outfall.
    d8_file : str | Path = None
        Path to a D8 flow direction raster if it has already been generated, if none, will generate a D8 raster for the given DEM.
    """
    
    rio = get_rasterio()

    # TODO: verify argument validity here
    if isinstance(inlets, (str, Path)):
        inlets = gpd.read_file(inlets)
    if isinstance(outfalls, (str, Path)):
        outfalls = gpd.read_file(outfalls)
    
    wbt = WhiteboxTools()
    
    # Create the flow direction raster
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
        
        if d8_file == None:
            out_flow_dir = Path(temp_dir) / "flow_dir_d8.tif"
            wbt.d8_pointer(
                dem=dem,
                output=out_flow_dir,
                esri_pntr=False
            )
        else:
            out_flow_dir = d8_file
            
        with rio.open(out_flow_dir) as src:
            d8_arr = src.read(1)
            r_crs = src.crs
            r_transform = src.transform
    
    # get gdfs with sampled row & column from input DEM
    sampled_inlets = sample_raster_points(inlets, dem)
    sampled_outfalls = sample_raster_points(outfalls, dem)
    
    # prepare outfalls dictionary
    outfall_locs = sampled_outfalls[[outfall_id_field, 'row', 'col']].set_index(outfall_id_field).to_dict(orient='index')

    outfall_locations = {}
    for of in outfall_locs.keys():
        outfall_locations[(outfall_locs[of]['row'], outfall_locs[of]['col'])] = of
        
    # prepare inlets dictionary
    inlet_locs = sampled_inlets[[inlet_id_field, 'row', 'col']].set_index(inlet_id_field).to_dict(orient='index')

    inlet_locations = {}
    for inl in inlet_locs.keys():
        inlet_locations[inl] = (inlet_locs[inl]['row'], inlet_locs[inl]['col'])
        
    # prepare connections dictionary
    inlet_connections = {}
    for _, r in sampled_inlets.iterrows():
        of = r[connection_field]
        
        if of not in inlet_connections:
            inlet_connections[of] = []
        
        inlet_connections[of].append(r[inlet_id_field])
        
    # add leftover outfalls that arent exit points for any inlets
    for _, o in sampled_outfalls.iterrows():
        out_f = o[outfall_id_field]
        
        if out_f not in inlet_connections:
            inlet_connections[out_f] = []
            
    # run ASI
    with rio.open(out_flow_dir) as src:
        d8_arr = src.read(1)
        r_crs = src.crs
        r_transform = src.transform
        
    # prep the ASI class    
    sewershed = ASI(
        d8_flow_direction_raster = d8_arr.astype(np.int32),
        inlet_connections=inlet_connections,
        outfall_locations=outfall_locations,
        inlet_locations=inlet_locations
    )
    
    # run ASI for every seed 
    # seed_mask, seeds = sewershed.get_seed_cells(d8_arr, sewershed.inlet_mask)
    # for r,c in seeds:
    #     sewershed.iterative_asi(r,c,f"{r}_{c}")
        
    sewershed.iterative_asi(23239,10587,f"BCoutlet")
    
    # save the output accumulated raster the specified filepath
    with rio.open(
        output,
        'w',
        driver='GTiff',
        height=sewershed.d8_watershed.shape[0],
        width=sewershed.d8_watershed.shape[1],
        count=1,
        dtype=sewershed.d8_accum.dtype,
        crs=r_crs,
        transform=r_transform,
    ) as dst:
        dst.write(sewershed.d8_accum, 1)
        
# combined function for thalweg/single use
def asi_watershed(
    dem: str | Path,
    output: str | Path,
    inlets: str | Path | gpd.GeoDataFrame,
    outfalls: str | Path | gpd.GeoDataFrame,
    inlet_id_field: str,
    outfall_id_field: str,
    connection_field: str,
    pour_points: str | Path | gpd.GeoDataFrame | tuple | list = [],
    watershed_type: str = "OUTLET",
    d8_file: str | Path = None
):
    """
    Given paths to a DEM and relevant rasters, generates a D8 flow direction raster.
    When inlet and outfalls locations are provided alongside connection information, 
    ASI is used to correctly route flow from inlets to outfalls.

    Parameters
    ----------
    dem : str | Path
        Path to a hydrologically corrected DEM.
    output : str | Path
        Path to output the accumulated raster to.
    inlets : str | Path | gpd.GeoDataFrame
        A point vector file or GeoDataFrame with the locations of inlets and their respective connections to an outfall.
    outfalls : str | Path | gpd.GeoDataFrame
        A point vector file or GeoDataFrame with the locations of outfalls.
    inlet_id_field : str
        The column name representing the ID of inlets.
    outfall_id_field : str
        The column name representing the ID of outfalls.
    connection_field : str
        The column name in the inlet data relating each inlet to an outfall.
    pour_points : str | Path | gpd.GeoDataFrame | tuple, optional
        Path to a vector file, a geodataframe, or a tuple with row/column values for the given DEM, or a list of tuples representing pour points for the desired watersheds.
        If a tuple is inputed, the row/column must be used and not georeference coordinates. If any row/column is outside the bounds of the raster, the point will be ignored.
        by default, empty list (gets watersheds for every pour point as determined by seed cells)
    watershed_type : str, optional
            Defines how to assign watershed classes. 
            Options: 
                - OUTFALL (Give each outfall a catchment), 
                - OUTLET (catchments for seed cells/edges only), 
                - INLET (Give each Inlet a catchment). 
            by default "OUTLET"
    d8_file : str | Path = None
        Path to a D8 flow direction raster if it has already been generated, if none, will generate a D8 raster for the given DEM.
    """

    rio = get_rasterio()
    
    # TODO: verify argument validity here
    if isinstance(inlets, (str, Path)):
        inlets = gpd.read_file(inlets)
    if isinstance(outfalls, (str, Path)):
        outfalls = gpd.read_file(outfalls)
    
    # get positions of given pour points
    if isinstance(pour_points, (str | Path)):
        pour_points = gpd.read_file(pour_points)
    
    # sample coordinate pour points on grid & convert to a list of tuples
    if isinstance(pour_points, (gpd.GeoDataFrame)):
        pour_points = sample_raster_points(pour_points, dem)
        pour_points = list(zip(pour_points['row'], pour_points['col']))
    
    # at this point pour_points should be either a tuple or a list
    if isinstance(pour_points, (tuple)):
        pour_points = [pour_points]
    elif not isinstance(pour_points, (list)):
        raise ValueError(f"{type(pour_points)} is not a valid input type for pour_points.")
    
    wbt = WhiteboxTools()
    
    # Create the flow direction raster
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
        
        if d8_file == None:
            out_flow_dir = Path(temp_dir) / "flow_dir_d8.tif"
            wbt.d8_pointer(
                dem=dem,
                output=out_flow_dir,
                esri_pntr=False
            )
        else:
            out_flow_dir = d8_file
            
        with rio.open(out_flow_dir) as src:
            d8_arr = src.read(1)
            r_crs = src.crs
            r_transform = src.transform
    
    # get gdfs with sampled row & column from input DEM
    sampled_inlets = sample_raster_points(inlets, dem)
    sampled_outfalls = sample_raster_points(outfalls, dem)
    
    # prepare outfalls dictionary
    outfall_locs = sampled_outfalls[[outfall_id_field, 'row', 'col']].set_index(outfall_id_field).to_dict(orient='index')

    outfall_locations = {}
    for of in outfall_locs.keys():
        outfall_locations[(outfall_locs[of]['row'], outfall_locs[of]['col'])] = of
        
    # prepare inlets dictionary
    inlet_locs = sampled_inlets[[inlet_id_field, 'row', 'col']].set_index(inlet_id_field).to_dict(orient='index')

    inlet_locations = {}
    for inl in inlet_locs.keys():
        inlet_locations[inl] = (inlet_locs[inl]['row'], inlet_locs[inl]['col'])
        
    # prepare connections dictionary
    inlet_connections = {}
    for _, r in sampled_inlets.iterrows():
        of = r[connection_field]
        
        if of not in inlet_connections:
            inlet_connections[of] = []
        
        inlet_connections[of].append(r[inlet_id_field])
        
    # add leftover outfalls that arent exit points for any inlets
    for _, o in sampled_outfalls.iterrows():
        out_f = o[outfall_id_field]
        
        if out_f not in inlet_connections:
            inlet_connections[out_f] = []
            
    # run ASI
    with rio.open(out_flow_dir) as src:
        d8_arr = src.read(1)
        r_crs = src.crs
        r_transform = src.transform
        
    # prep the ASI class    
    sewershed = ASI(
        d8_flow_direction_raster = d8_arr.astype(np.int32),
        inlet_connections=inlet_connections,
        outfall_locations=outfall_locations,
        inlet_locations=inlet_locations,
        watershed_type=watershed_type
    )
    
    if len(pour_points) < 1:
        # run ASI for every seed
        seed_mask, pour_points = sewershed.get_seed_cells(d8_arr, sewershed.inlet_mask)
        
    for r,c in pour_points:
        sewershed.iterative_asi(r,c,f"{r}_{c}")
        
    # sewershed.iterative_asi(23239,10587,f"BCoutlet")
    
    # save the output accumulated raster the specified filepath
    with rio.open(
        output,
        'w',
        driver='GTiff',
        height=sewershed.d8_watershed.shape[0],
        width=sewershed.d8_watershed.shape[1],
        count=1,
        dtype=sewershed.d8_watershed.dtype,
        crs=r_crs,
        transform=r_transform,
    ) as dst:
        dst.write(sewershed.d8_watershed, 1)

def asi_mass_flux(
    dem: str | Path,
    loading: str | Path,
    efficiency: str | Path,
    absorption: str | Path,
    output: str | Path,
    inlets: str | Path | gpd.GeoDataFrame,
    outfalls: str | Path | gpd.GeoDataFrame,
    inlet_id_field: str,
    outfall_id_field: str,
    connection_field: str,
    d8_file: str | Path = None
):
    """
    Given paths to a DEM and relevant rasters, generates a D8 flow direction raster, 
    and calculates flow accumulation with a mass flux formula. 
    When inlet and outfalls locations are provided alongside connection information, 
    ASI is used to correctly route flow from inlets to outfalls.

    Parameters
    ----------
    dem : str | Path
        Path to a hydrologically corrected DEM.
    loading : str | Path
        Path to a raster where cells represent the loading amount for the calculation.
    efficiency : str | Path
        Path to a raster where cells represent the proportion of flow carried forward to the next cell.
    absorption : str | Path
        Path to a raster where cells represent the amount of flow lost between each cell.
    output : str | Path
        Path to output the accumulated raster to.
    inlets : str | Path | gpd.GeoDataFrame
        A point vector file or GeoDataFrame with the locations of inlets and their respective connections to an outfall.
    outfalls : str | Path | gpd.GeoDataFrame
        A point vector file or GeoDataFrame with the locations of outfalls.
    inlet_id_field : str
        The column name representing the ID of inlets.
    outfall_id_field : str
        The column name representing the ID of outfalls.
    connection_field : str
        The column name in the inlet data relating each inlet to an outfall.
    """

    rio = get_rasterio()

    # TODO: verify argument validity here
    if isinstance(inlets, (str, Path)):
        inlets = gpd.read_file(inlets)
    if isinstance(outfalls, (str, Path)):
        outfalls = gpd.read_file(outfalls)
    
    wbt = WhiteboxTools()
    
    # Create the flow direction raster
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
        
        if d8_file == None:
            out_flow_dir = Path(temp_dir) / "flow_dir_d8.tif"
            wbt.d8_pointer(
                dem=dem,
                output=out_flow_dir,
                esri_pntr=False
            )
        else:
            out_flow_dir = d8_file
            
        with rio.open(out_flow_dir) as src:
            d8_arr = src.read(1)
            r_crs = src.crs
            r_transform = src.transform
    
    # wait until the whiteboxtools process if finished and the file is written
    time_counter = 0
    print("waiting for processing to finish")
    while not os.path.exists(out_flow_dir):
        time.sleep(1)
        time_counter += 1
        if time_counter > 100:
            print(f"NWtrace timed out on {out_flow_dir} after {time_counter} seconds")
            break
    
    # get gdfs with sampled row & column from input DEM
    sampled_inlets = sample_raster_points(inlets, dem)
    sampled_outfalls = sample_raster_points(outfalls, dem)
    
    # prepare outfalls dictionary
    outfall_locs = sampled_outfalls[[outfall_id_field, 'row', 'col']].set_index(outfall_id_field).to_dict(orient='index')

    outfall_locations = {}
    for of in outfall_locs.keys():
        outfall_locations[(outfall_locs[of]['row'], outfall_locs[of]['col'])] = of
        
    # prepare inlets dictionary
    inlet_locs = sampled_inlets[[inlet_id_field, 'row', 'col']].set_index(inlet_id_field).to_dict(orient='index')

    inlet_locations = {}
    for inl in inlet_locs.keys():
        inlet_locations[inl] = (inlet_locs[inl]['row'], inlet_locs[inl]['col'])
        
    # prepare connections dictionary
    inlet_connections = {}
    for _, r in sampled_inlets.iterrows():
        of = r[connection_field]
        
        if of not in inlet_connections:
            inlet_connections[of] = []
        
        inlet_connections[of].append(r[inlet_id_field])
        
    # add leftover outfalls that arent exit points for any inlets
    for _, o in sampled_outfalls.iterrows():
        out_f = o[outfall_id_field]
        
        if out_f not in inlet_connections:
            inlet_connections[out_f] = []
            
    # run ASI
        
    # prep the ASI class    
    sewershed = ASI(
        d8_flow_direction_raster = d8_arr.astype(np.int32),
        inlet_connections=inlet_connections,
        outfall_locations=outfall_locations,
        inlet_locations=inlet_locations
    )
    
    # run ASI for every seed 
    # seed_mask, seeds = sewershed.get_seed_cells(d8_arr, sewershed.inlet_mask)
    # for r,c in seeds:
    #     sewershed.iterative_asi_mass_flux(loading, efficiency, absorption, r,c,f"{r}_{c}")
    
    sewershed.iterative_asi_mass_flux(loading, efficiency, absorption, 23239,10587,f"BCoutlet")
    
    # save the output accumulated raster the specified filepath
    with rio.open(
        output,
        'w',
        driver='GTiff',
        height=sewershed.d8_watershed.shape[0],
        width=sewershed.d8_watershed.shape[1],
        count=1,
        dtype=sewershed.d8_accum.dtype,
        crs=r_crs,
        transform=r_transform,
    ) as dst:
        dst.write(sewershed.d8_accum, 1)