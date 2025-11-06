import cv2
import numpy as np
import os
import json
import pickle
from PIL import Image
from google import genai
from moveDetection import BoardState
from test_moves import get_lichess_best_move
from boxCoordinates import BoxCoordinates
import chess

def detect_white_move_from_frame(board, detected_state):
    previous_board_state = [['empty' for _ in range(8)] for _ in range(8)]
    for square in chess.SQUARES:
        piece = board.piece_at(square)
        file = chess.square_file(square)  # 0-7 (a-h)
        rank = chess.square_rank(square)  # 0-7 (1-8)
        col = 7 - file  # h->a maps to 0->7
        row = rank      # 1->8 maps to 0->7
        if piece:
            previous_board_state[row][col] = 'piece-white' if piece.color == chess.WHITE else 'piece-black'

    from_square = None
    to_square = None
    for row in range(8):
        for col in range(8):
            before = previous_board_state[row][col]
            after = detected_state[row][col]
            if before != after:
                file = 7 - col  # 0->7 maps to h->a
                rank = row      # 0->7 maps to 1->8
                square = chess.square(file, rank)
                if before != 'empty' and after == 'empty':
                    from_square = square
                elif before == 'empty' and after != 'empty':
                    to_square = square

    if from_square is None or to_square is None:
        raise Exception("Could not detect a valid move from the frame.")

    move_uci = chess.square_name(from_square) + chess.square_name(to_square)
    return move_uci

class ChessPipeline:
    def __init__(self):
        # Load camera calibration
        with open("cameraMatrix.pkl", 'rb') as f:
            self.camera_matrix = np.asarray(pickle.load(f), dtype=float)
        with open("dist.pkl", 'rb') as f:
            self.dist_coeffs = np.asarray(pickle.load(f), dtype=float)

        # Initialize ArUco detector
        self.marker_length = 5.0 / 100.0  # 5cm in meters
        self.aruco_dict = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
        self.parameters = cv2.aruco.DetectorParameters()
        self.corner_map = {0:2, 1:3, 2:0, 3:1}

        # Initialize board state
        self.board_state = BoardState()
        self.coords = BoxCoordinates()
        
        # Initialize Gemini API keys
        self.keys = [
            os.getenv("geminiApiKey"),
            os.getenv("geminiApiKey2"),
            os.getenv("geminiApiKey3"),
            os.getenv("geminiApiKey4"),
        ]
        self.current_key_index = 0

        # Create output directories
        os.makedirs("grid_piece", exist_ok=True)

    def detect_markers(self, frame):
        corners_list, ids, _ = cv2.aruco.detectMarkers(
            frame, self.aruco_dict, parameters=self.parameters
        )
        if ids is None:
            return None, None, None

        ids = ids.flatten()
        rvecs, tvecs, _ = cv2.aruco.estimatePoseSingleMarkers(
            corners_list, self.marker_length,
            self.camera_matrix, self.dist_coeffs
        )

        # Get board corners
        src_pts = np.zeros((4,2), dtype=np.float32)
        for idx, mid in enumerate(ids):
            mid = int(mid)
            if mid not in self.corner_map:
                continue
            pix = corners_list[idx].reshape(4,2)
            bidx = self.corner_map[mid]
            src_pts[bidx] = pix[bidx]

        return src_pts, corners_list, ids

    def process_frame(self, frame):
        # Detect markers
        src_pts, corners_list, ids = self.detect_markers(frame)
        if src_pts is None:
            print("No markers detected!")
            return frame

        # Draw grid on frame
        self.draw_grid(frame, src_pts)
        
        # Compute grid size
        pixel_per_m = np.linalg.norm(src_pts[0] - src_pts[1]) / self.marker_length
        PIX_PER_INCH = pixel_per_m * 0.0254
        GRID_PIX = int(round(2.2 * PIX_PER_INCH))
        size = GRID_PIX * 8

        # Warp perspective
        dst_pts = np.array([[0,0],[size,0],[size,size],[0,size]], dtype=np.float32)
        H = cv2.getPerspectiveTransform(src_pts, dst_pts)
        flat_grid = cv2.warpPerspective(frame, H, (size,size))

        # Save grid cells
        for r in range(8):
            for c in range(8):
                y0,y1 = r*GRID_PIX,(r+1)*GRID_PIX
                x0,x1 = c*GRID_PIX,(c+1)*GRID_PIX
                cell = flat_grid[y0:y1, x0:x1]
                cv2.imwrite(f"grid_piece/piece_r{r}_c{c}.png", cell)

        # Classify pieces using LLM
        results = self.classify_pieces()
        
        # Update detection.json
        self.update_detection_json(results)
        
        # Detect moves and get best response
        self.process_moves()

        return frame

    def classify_pieces(self):
        results = []
        for r in range(8):
            for c in range(8):
                filename = f"piece_r{r}_c{c}.png"
                image_path = os.path.join("grid_piece", filename)
                
                if not os.path.isfile(image_path):
                    continue

                label = "error"
                attempts = 0
                while attempts < len(self.keys):
                    key = self.keys[self.current_key_index]
                    
                    if not key:
                        self.current_key_index = (self.current_key_index + 1) % len(self.keys)
                        attempts += 1
                        continue

                    try:
                        client = genai.Client(api_key=key)
                        img = Image.open(image_path)
                        response = client.models.generate_content(
                            model="gemini-2.0-flash-exp",
                            contents=[
                                img,
                                (
                                    "You will be given a top-down photo of a square. "
                                    "Your task is to check if the square has a circular object and classify into one of three categories: "
                                    "empty, object, object-golden. "
                                    "Respond with exactly one of these labels and nothing else."
                                )
                            ],
                        )
                        label = response.text.strip().lower()
                        break
                    except Exception as e:
                        print(f"Error with key {key}: {e}")
                        self.current_key_index = (self.current_key_index + 1) % len(self.keys)
                        attempts += 1

                results.append((r, c, label))
        return results

    def update_detection_json(self, results):
        detection_file = "detection.json"
        
        if os.path.exists(detection_file):
            with open(detection_file, "r") as f:
                data = json.load(f)
        else:
            data = []

        new_id = len(data) + 1
        run_entry = {
            "id": new_id,
            "results": [
                {"r": r, "c": c, "label": label}
                for r, c, label in results
            ]
        }

        data.append(run_entry)
        with open(detection_file, "w") as f:
            json.dump(data, f, indent=2)

    def process_moves(self):
        try:
            with open('detection.json', 'r') as f:
                data = json.load(f)
            
            if len(data) < 2:
                return

            # Get the last two frames
            prev_frame = data[-2]
            curr_frame = data[-1]

            # Convert frames to board states
            prev_state = [['empty' for _ in range(8)] for _ in range(8)]
            curr_state = [['empty' for _ in range(8)] for _ in range(8)]

            for cell in prev_frame['results']:
                prev_state[cell['r']][cell['c']] = cell['label']
            for cell in curr_frame['results']:
                curr_state[cell['r']][cell['c']] = cell['label']

            # Detect move
            detected_white_move = detect_white_move_from_frame(self.board_state.board, curr_state)
            white_move_obj = chess.Move.from_uci(detected_white_move)
            if white_move_obj in self.board_state.board.legal_moves:
                from_square = detected_white_move[:2]
                to_square = detected_white_move[2:]
                white_pickup, white_place = self.coords.get_move_coordinates(from_square, to_square)
                print(f"White move: {detected_white_move}")
                print(f"Robot coordinates - Pickup: {white_pickup}, Place: {white_place}")
                self.board_state.board.push(white_move_obj)
                print("\nBoard state after White move:")
                print(self.board_state.board)
                fen_after_white = self.board_state.board.fen()
                print(f"FEN after White move: {fen_after_white}")
                best_black_move = get_lichess_best_move(fen_after_white)
                print(f"Lichess best move for Black: {best_black_move}")
                black_move_obj = chess.Move.from_uci(best_black_move)
                if black_move_obj in self.board_state.board.legal_moves:
                    from_square = best_black_move[:2]
                    to_square = best_black_move[2:]
                    black_pickup, black_place = self.coords.get_move_coordinates(from_square, to_square)
                    print(f"Black move: {best_black_move}")
                    print(f"Robot coordinates - Pickup: {black_pickup}, Place: {black_place}")
                    self.board_state.board.push(black_move_obj)
                    print("\nBoard state after Black move:")
                    print(self.board_state.board)
                    print(f"FEN after Black move: {self.board_state.board.fen()}")
                else:
                    print(f"⚠ Illegal Black move detected: {best_black_move}")
            else:
                print(f"⚠ Illegal White move detected: {detected_white_move}")

        except Exception as e:
            print(f"Error processing moves: {e}")

    def draw_grid(self, img, src_pts, grid_size=8, color=(0,255,0), thickness=2):
        tl, tr, br, bl = src_pts
        for i in range(1, grid_size):
            α = i / float(grid_size)
            # vertical
            start = tuple((tl + α*(tr - tl)).astype(int))
            end = tuple((bl + α*(br - bl)).astype(int))
            cv2.line(img, start, end, color, thickness)
            # horizontal
            start = tuple((tl + α*(bl - tl)).astype(int))
            end = tuple((tr + α*(br - tr)).astype(int))
            cv2.line(img, start, end, color, thickness)

def main():
    pipeline = ChessPipeline()
    cap = cv2.VideoCapture(0)

    print("Press 'S' to capture and process frame")
    print("Press 'Q' to quit")

    while True:
        ret, frame = cap.read()
        if not ret:
            break

        # Display the frame
        cv2.imshow('Chess Pipeline', frame)

        key = cv2.waitKey(1) & 0xFF
        if key == ord('q'):
            break
        if key == ord('s'):
            print('Processing...')
            out = pipeline.process_frame(frame)
            cv2.imshow('Processed', out)
            cv2.waitKey(0)
            cv2.destroyWindow('Processed')

    cap.release()
    cv2.destroyAllWindows()

if __name__ == "__main__":
    main() 